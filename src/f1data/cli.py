"""`f1data build --year 2026 [--round N] [--session race] [--force] [--offline] [--out site/v1]`."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from f1data import transcribe, transcripts
from f1data.build import circuits, ids, radio, replay
from f1data.build.driver_stats import build_driver_stats
from f1data.build.drivers import active_driver_ids, build_drivers, build_teams
from f1data.build.finality import is_final
from f1data.build.grid import build_grid
from f1data.build.season import build_season
from f1data.build.session import (
    SessionMeta,
    build_laps,
    build_overtakes,
    build_practice_summary,
    build_quali,
    build_qualifying_summary,
    build_race_control,
    build_race_summary,
    build_strategy,
    f1db_quali_codes,
    f1db_retirement_reasons,
    f1db_starting_grid,
)
from f1data.build.standings import build_driver_standings, build_team_standings, title_context
from f1data.calendar import should_build, should_poll
from f1data.http import HttpClient, HttpError, OpenF1Locked
from f1data.io import is_complete, read_json, write_model
from f1data.manifest import write_manifest
from f1data.models.meta import PublishLag, SessionLag, TranscriptProgress
from f1data.models.season import RoundWinner
from f1data.sources import f1db, jolpica, multiviewer, openf1

log = logging.getLogger("f1data")

ROOT = Path.cwd()
SESSION_CODES = ["fp1", "fp2", "fp3", "sq", "sprint", "q", "race"]
GRID_OF = {"sq": "sprint", "q": "race"}  # qualifying session -> the race whose grid it sets
EXIT_LOCKED = 75  # EX_TEMPFAIL: OpenF1 locked during a live session; build.yml skips the poll or the run


class Build:
    def __init__(
        self,
        client: HttpClient,
        out: Path,
        year: int,
        now: datetime,
        force: bool,
        lag_file: Path,
        clock: Callable[[], datetime],
        transcripts_dir: Path | None = None,
    ) -> None:
        self.c = client
        self.out = out
        self.year = year
        self.now = now
        self.force = force
        self.lag_file = lag_file
        self.clock = clock
        previous = read_json(lag_file)
        self.lag = PublishLag.model_validate(previous).sessions if previous else {}
        self.lag_changed = False
        self.failures = 0
        self.locked = False
        self.written = 0
        self._f1db: dict[str, Any] | None = None
        self.transcripts_dir = transcripts_dir or ROOT / "transcripts"
        self._store: dict[str, Any] | None = None
        self._f1db_error: Exception | None = None

    def write(self, rel: str, model: Any) -> None:
        if write_model(self.out / rel, model):
            self.written += 1
            log.info("wrote %s", rel)

    def guarded(self, what: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except OpenF1Locked:
            raise  # every later OpenF1 request would fail too
        except Exception:  # one failure must not stop the run
            self.failures += 1
            log.exception("failed: %s", what)

    # ------------------------------------------------------------------ run

    def run(self, round_filter: int | None, session_filter: str | None) -> None:
        try:
            self.build_all(round_filter, session_filter)
        except OpenF1Locked as exc:
            # Not a failure: nothing is wrong with the data. Keep what was written, don't count this as a full
            # build, and let the next run pick up the rest.
            self.locked = True
            log.warning("OpenF1 is locked while a session is live; stopping, the next run retries (%s)", exc.url)
        if self.lag_changed:
            write_model(self.lag_file, PublishLag(generated_at=self.now, sessions=self.lag))
        full_build = round_filter is None and session_filter is None and not self.failures and not self.locked
        write_manifest(self.out, self.now, full_build)
        log.info("done: %d files written, %d failures, requests %s", self.written, self.failures, self.c.request_counts)

    def build_all(self, round_filter: int | None, session_filter: str | None) -> None:
        c, y = self.c, self.year
        self.meetings = openf1.meetings(c, y)
        self.sessions = openf1.sessions(c, y)
        self.schedule = jolpica.schedule(c, y)
        self.results = jolpica.results(c, y)
        self.qualifying = jolpica.qualifying(c, y)
        self.sprint = jolpica.sprint(c, y)
        self.weekends = ids.match_weekends(self.schedule, self.meetings, self.sessions)
        self.known = ids.season_drivers(self.results, self.qualifying, self.sprint)
        self.completed = {int(r["round"]) for r in self.results}

        self.guarded("season", self.build_season)
        selected = [w for w in self.weekends if round_filter in (None, w.round)]
        for w in selected:
            self.guarded(f"circuit {w.circuit_id}", lambda w=w: self.build_circuit(w))
        self.guarded("drivers/teams", self.build_drivers_teams)
        self.guarded("standings", self.build_standings)
        self.guarded("driver-stats", self.build_driver_stats)
        for w in selected:
            for code in SESSION_CODES:
                if session_filter in (None, code) and code in w.sessions:
                    self.guarded(f"round {w.round} {code}", lambda w=w, code=code: self.build_session(w, code))
                if session_filter in (None, code) and code in w.sessions:
                    self.guarded(f"round {w.round} {code} radio", lambda w=w, code=code: self.build_radio(w, code))
                if code in ("race", "sprint") and session_filter in (None, code) and code in w.sessions:
                    self.guarded(f"round {w.round} {code} replay", lambda w=w, code=code: self.build_replay(w, code))
                if code in GRID_OF and session_filter in (None, code, GRID_OF[code]) and code in w.sessions:
                    grid = GRID_OF[code]
                    self.guarded(f"round {w.round} {grid} grid", lambda w=w, grid=grid: self.build_grid(w, grid))
        # Again, so a race summary published from OpenF1 in this run puts its winner on the calendar now.
        self.guarded("season", self.build_season)
        self.guarded("transcript progress", self.write_transcript_progress)

    # ------------------------------------------------------------------ season-level

    def build_season(self) -> None:
        cancelled = ids.cancelled_meetings(self.meetings)
        self.write(
            f"{self.year}/season.json",
            build_season(
                self.year,
                self.weekends,
                cancelled,
                self.completed,
                self.results,
                self.f1db(),
                self.now,
                self.provisional_winners(),
            ),
        )

    def provisional_winners(self) -> dict[int, RoundWinner]:
        """P1 of each race summary published from OpenF1 only, for rounds Jolpica doesn't have yet."""
        out = {}
        for w in self.weekends:
            if w.round in self.completed:
                continue
            summary = read_json(self.out / str(self.year) / str(w.round) / "race" / "summary.json")
            if not isinstance(summary, dict) or summary.get("provisional") is not True:
                continue
            p1 = next((r for r in summary.get("results", []) if r.get("position") == 1), None)
            if p1:
                out[w.round] = RoundWinner(driver_id=p1["driverId"], team_id=p1["teamId"])
        return out

    def build_circuit(self, w: ids.Weekend) -> None:
        rel = f"circuits/{w.circuit_id}.json"
        existing = read_json(self.out / rel)
        if not self.force and existing and existing.get("season") == self.year and existing.get("source") == "official":
            return
        name = next(r["Circuit"]["circuitName"] for r in self.schedule if int(r["round"]) == w.round)
        if w.circuit_info_url:
            try:
                mv = multiviewer.circuit(self.c, w.circuit_info_url)
                self.write(rel, circuits.from_multiviewer(w.circuit_id, name, self.year, mv, self.now))
                return
            except (HttpError, ValueError, KeyError) as exc:
                log.warning("MultiViewer failed for %s (%s); trying location fallback", w.circuit_id, exc)
        if existing:
            return  # keep whatever we have rather than downgrading
        samples = self.fastest_lap_location(w)
        if samples:
            self.write(rel, circuits.from_location(w.circuit_id, name, self.year, samples, self.now))
        else:
            log.warning("no circuit data for %s yet", w.circuit_id)

    def fastest_lap_location(self, w: ids.Weekend) -> list[dict[str, Any]]:
        race = w.sessions.get("race")
        if not race or ids.parse_utc(race["date_end"]) > self.now:
            return []
        laps = [lap for lap in openf1.laps(self.c, race["session_key"]) if lap.get("lap_duration")]
        if not laps:
            return []
        best = min(laps, key=lambda lap: lap["lap_duration"])
        start = ids.parse_utc(best["date_start"])
        end = start + timedelta(seconds=best["lap_duration"])
        return openf1.location(
            self.c,
            race["session_key"],
            best["driver_number"],
            start.strftime("%Y-%m-%dT%H:%M:%S"),
            end.strftime("%Y-%m-%dT%H:%M:%S"),
            final=True,
        )

    def latest_race(self) -> tuple[ids.Weekend, ids.IdMap, list[dict[str, Any]]] | None:
        done = [w for w in self.weekends if w.round in self.completed and "race" in w.sessions]
        if not done:
            return None
        w = max(done, key=lambda w: w.round)
        sk = w.sessions["race"]["session_key"]
        drivers = openf1.drivers(self.c, sk, final=self.final(w, "race"))
        return w, self.idmap(w, drivers), drivers

    def build_drivers_teams(self) -> None:
        latest = self.latest_race()
        drivers, idmap = (latest[2], latest[1]) if latest else ([], ids.IdMap({}, {}))
        y = self.year
        out = build_drivers(y, self.known, self.results, drivers, idmap, self.f1db(), self.now)
        self.write(f"{y}/drivers.json", out)
        self.write(f"{y}/teams.json", build_teams(y, self.results, drivers, idmap, self.now))

    def build_standings(self) -> None:
        y = self.year
        weekends = {w.round: w for w in self.weekends}
        drivers, teams = {}, {}
        for rnd in sorted(self.completed):
            final = rnd in weekends and self.final(weekends[rnd], "race")
            drivers[rnd] = jolpica.driver_standings(self.c, y, rnd, final=final)
            teams[rnd] = jolpica.constructor_standings(self.c, y, rnd, final=final)
        active = active_driver_ids(self.results)
        ctx = title_context(self.schedule, self.results, self.sprint)
        self.write(f"{y}/standings/drivers.json", build_driver_standings(y, drivers, active, ctx, self.now))
        self.write(f"{y}/standings/teams.json", build_team_standings(y, teams, ctx, self.now))

    def f1db(self) -> dict[str, Any]:
        if self._f1db is None:
            if self._f1db_error is not None:
                raise self._f1db_error
            try:
                self._f1db = f1db.download_json_single(self.c, f1db.latest_tag(self.c))
            except Exception as exc:  # remembered so a failing source isn't retried for every file
                self._f1db_error = exc
                raise
        return self._f1db

    def session_f1db(self) -> dict[str, Any]:
        """F1DB for session files, which must not depend on it: empty when unavailable, so the F1DB-derived
        fields (qualifying status codes, retirement reasons) fall back or stay null until a later run."""
        try:
            return self.f1db()
        except OpenF1Locked:
            raise
        except Exception as exc:  # noqa: BLE001 - any F1DB failure; session files must still be built
            log.warning("F1DB unavailable, session files built without it: %s", exc)
            return {}

    def build_driver_stats(self) -> None:
        db = self.f1db()
        out = build_driver_stats(self.year, self.known, self.results, self.qualifying, self.sprint, db, self.now)
        self.write(f"{self.year}/driver-stats.json", out)

    # ------------------------------------------------------------------ sessions

    def final(self, w: ids.Weekend, code: str) -> bool:
        s = w.sessions.get(code)
        return bool(s) and is_final(ids.parse_utc(s["date_end"]), w.round in self.completed, self.now)

    def idmap(self, w: ids.Weekend, openf1_drivers: list[dict[str, Any]]) -> ids.IdMap:
        rows = next((r for r in self.results if int(r["round"]) == w.round), None) or next(
            (r for r in self.qualifying if int(r["round"]) == w.round), {}
        )
        return ids.session_ids(openf1_drivers, ids.round_entries(rows) if rows else {}, self.known)

    def jolpica_rows(self, races: list[dict[str, Any]], rnd: int, key: str) -> list[dict[str, Any]] | None:
        race = next((r for r in races if int(r["round"]) == rnd), None)
        return race[key] if race else None

    def starting_grid(self, w: ids.Weekend, code: str, final: bool) -> list[dict[str, Any]]:
        """OpenF1 starting grid of a race or sprint. OpenF1 keys a meeting's grids to the qualifying session that
        set them (q for the race, sq for the sprint), so a sprint weekend returns both."""
        quali = w.sessions.get("q" if code == "race" else "sq")
        if quali is None:
            return []
        rows = openf1.starting_grid(self.c, w.meeting_key, final=final)
        return [g for g in rows if g.get("session_key") == quali["session_key"]]

    def build_grid(self, w: ids.Weekend, code: str) -> None:
        """grid.json of a race or sprint, once its qualifying session has ended and published quali.json."""
        quali_code = "q" if code == "race" else "sq"
        qs = w.sessions.get(quali_code)
        if code not in w.sessions or qs is None or ids.parse_utc(qs["date_end"]) > self.now:
            return
        rel = f"{self.year}/{w.round}/{code}"
        if not self.force and is_complete(self.out / rel, "grid.json"):
            log.debug("skip %s/grid.json (complete)", rel)
            return
        quali = read_json(self.out / str(self.year) / str(w.round) / quali_code / "quali.json")
        if not isinstance(quali, dict):
            return
        final = self.final(w, code)
        jolpica_rows = (
            self.jolpica_rows(self.results, w.round, "Results")
            if code == "race"
            else self.jolpica_rows(self.sprint, w.round, "SprintResults")
        )
        idmap = self.idmap(w, openf1.drivers(self.c, qs["session_key"], final=final))
        f1db_rows = f1db_starting_grid(self.session_f1db(), w.race_start.date(), sprint=code == "sprint")
        grid = build_grid(
            SessionMeta(
                year=self.year, round=w.round, session=code, provisional=False, final=final, generated_at=self.now
            ),
            quali,
            idmap,
            jolpica_rows,
            self.starting_grid(w, code, final),
            f1db_rows,
        )
        if grid is not None:
            self.write(f"{rel}/grid.json", grid)

    def build_radio(self, w: ids.Weekend, code: str) -> None:
        """radio.json of any session with team radio, once it has ended; transcripts come from the store on main
        (written by the owner's Mac, which can download the audio; Actions runners get 403). Rebuilt every run: the
        clips are cached once final and the store may have new entries."""
        s = w.sessions[code]
        if ids.parse_utc(s["date_end"]) > self.now:
            return
        final = self.final(w, code)
        c, sk = self.c, s["session_key"]
        clips = openf1.team_radio(c, sk, final=final)
        if not clips:
            return
        built = radio.build_radio(
            SessionMeta(
                year=self.year,
                round=w.round,
                session=code,
                provisional=code in ("race", "sprint") and not self.has_jolpica(w, code),
                final=final,
                generated_at=self.now,
            ),
            clips,
            self.idmap(w, openf1.drivers(c, sk, final=final)),
            openf1.laps(c, sk, final=final),
            openf1.race_control(c, sk, final=final),
            s["date_start"],
            self.transcript_store(),
        )
        if built is not None:
            self.write(f"{self.year}/{w.round}/{code}/radio.json", built)

    def has_jolpica(self, w: ids.Weekend, code: str) -> bool:
        rows = (
            self.jolpica_rows(self.results, w.round, "Results")
            if code == "race"
            else self.jolpica_rows(self.sprint, w.round, "SprintResults")
        )
        return bool(rows)

    def transcript_store(self) -> dict[str, Any]:
        if self._store is None:
            self._store = transcripts.load(transcripts.store_path(self.transcripts_dir, self.year))
        return self._store

    def write_transcript_progress(self) -> None:
        """meta/transcripts.json (outside v1/, next to lag.json): the season's clips and how many are transcribed."""
        total = done = silent = 0
        for path in (self.out / str(self.year)).glob("*/*/radio.json"):
            for clip in (read_json(path) or {}).get("clips", []):
                total += 1
                if clip.get("transcribed"):
                    done += 1
                    silent += clip.get("transcript") is None
        store = self.transcript_store()
        progress = TranscriptProgress(
            generated_at=self.now,
            year=self.year,
            clips=total,
            transcribed=done,
            pending=total - done,
            no_speech=silent,
            store_updated_at=store["updatedAt"],
        )
        write_model(self.lag_file.parent / "transcripts.json", progress)

    def build_replay(self, w: ids.Weekend, code: str) -> None:
        """replay.json of a race or sprint once its summary is published and OpenF1 has location to the chequered
        flag. Location (~3 MB per driver) is fetched once, uncached; later runs only refresh the header and statuses
        until the file is final. `--force` refetches everything."""
        s = w.sessions[code]
        if ids.parse_utc(s["date_end"]) > self.now:
            return
        rel = f"{self.year}/{w.round}/{code}"
        summary = read_json(self.out / rel / "summary.json")
        strategy = read_json(self.out / rel / "strategy.json")
        race_control = read_json(self.out / rel / "race-control.json")
        if not isinstance(summary, dict) or not isinstance(strategy, dict) or not isinstance(race_control, dict):
            return
        jolpica = self.jolpica_rows(
            self.results if code == "race" else self.sprint, w.round, "Results" if code == "race" else "SprintResults"
        )
        final = self.final(w, code)
        meta = SessionMeta(
            year=self.year, round=w.round, session=code, provisional=not jolpica, final=final, generated_at=self.now
        )
        existing = read_json(self.out / rel / "replay.json")
        if isinstance(existing, dict) and not self.force:
            if existing.get("final") is not True:
                self.write(f"{rel}/replay.json", replay.refresh(existing, meta, summary))
            return
        if final and not self.force:
            # Final without a replay: OpenF1 never had complete location for it (2026 round 6). Don't ask every run.
            log.debug("skip %s replay: final without location", rel)
            return
        c, sk = self.c, s["session_key"]
        laps = openf1.laps(c, sk, final=final)
        rc = openf1.race_control(c, sk, final=final)
        origin, flag = replay.race_start(laps, rc), replay.chequered(rc)
        if origin is None or flag is None:
            log.info("skip %s replay: no race start or chequered flag yet", rel)
            return
        drivers = openf1.drivers(c, sk, final=final)
        idmap = self.idmap(w, drivers)
        order = {r["driverId"]: i for i, r in enumerate(summary.get("results", []))}
        numbers = sorted((n for n, d in idmap.drivers.items() if d in order), key=lambda n: order[idmap.drivers[n]])
        window = (_iso(origin - replay.FORMATION_LOOKBACK_MS), _iso(flag + replay.CHEQUERED_CAP_MS + 60_000))
        started = time.monotonic()
        locations: dict[int, list[dict[str, Any]]] = {}
        for i, n in enumerate(numbers):
            rows = openf1.location(c, sk, n, *window, final=final, cache=False)
            if i == 0 and (not rows or replay.ms(max(r["date"] for r in rows)) < flag - 30_000):
                log.info("skip %s replay: OpenF1 location doesn't reach the chequered flag yet", rel)
                return
            locations[n] = rows
        built = replay.build_replay(
            meta,
            idmap,
            locations,
            laps,
            openf1.position(c, sk, final=final),
            openf1.intervals(c, sk, final=final),
            rc,
            summary,
            strategy,
            race_control,
            (read_json(self.out / "circuits" / f"{w.circuit_id}.json") or {}).get("polyline"),
        )
        if built is None:
            return
        self.write(f"{rel}/replay.json", built)
        log.info("built %s/replay.json in %.0f s (%d location requests)", rel, time.monotonic() - started, len(numbers))

    def build_session(self, w: ids.Weekend, code: str) -> None:
        s = w.sessions[code]
        if ids.parse_utc(s["date_end"]) > self.now:
            return
        rel = f"{self.year}/{w.round}/{code}"
        if not self.force and is_complete(self.out / rel):
            log.debug("skip %s (complete)", rel)
            return
        jolpica_rows = None
        if code == "race":
            jolpica_rows = self.jolpica_rows(self.results, w.round, "Results")
        elif code == "sprint":
            jolpica_rows = self.jolpica_rows(self.sprint, w.round, "SprintResults")
        final = self.final(w, code)
        provisional = code in ("race", "sprint") and not jolpica_rows
        meta = SessionMeta(
            year=self.year, round=w.round, session=code, provisional=provisional, final=final, generated_at=self.now
        )
        c, sk = self.c, s["session_key"]
        drivers = openf1.drivers(c, sk, final=final)
        idmap = self.idmap(w, drivers)
        results = openf1.session_result(c, sk, final=final)
        weather = openf1.weather(c, sk, final=final)
        laps = openf1.laps(c, sk, final=final)
        stints = openf1.stints(c, sk, final=final)
        rc = openf1.race_control(c, sk, final=final)
        is_race = code in ("race", "sprint")
        position = openf1.position(c, sk, final=final) if is_race else []
        intervals = openf1.intervals(c, sk, final=final) if is_race else []
        pit = openf1.pit(c, sk, final=final) if is_race else []

        if is_race:
            if not jolpica_rows and not results:
                log.info("skip %s: no classification from Jolpica or OpenF1 yet", rel)
                return
            if not jolpica_rows:
                log.info("%s: classification from OpenF1 until Jolpica has round %d", rel, w.round)
            grid = self.starting_grid(w, code, final)
            reasons = f1db_retirement_reasons(self.session_f1db(), w.race_start.date(), sprint=code == "sprint")
            summary = build_race_summary(
                meta, jolpica_rows, results, weather, idmap, grid, rc, reasons, drivers, laps=laps
            )
            self.write(f"{rel}/overtakes.json", build_overtakes(meta, openf1.overtakes(c, sk, final=final), idmap))
        elif code in ("q", "sq"):
            jq = self.jolpica_rows(self.qualifying, w.round, "QualifyingResults") if code == "q" else None
            codes = f1db_quali_codes(self.session_f1db(), w.race_start.date(), sprint=code == "sq")
            summary = build_qualifying_summary(meta, results, weather, idmap, jq, codes, drivers, rc)
            self.write(f"{rel}/quali.json", build_quali(meta, results, idmap, jq, codes))
        else:
            summary = build_practice_summary(meta, results, laps, stints, weather, idmap, drivers, rc)
        self.write(f"{rel}/laps.json", build_laps(meta, laps, position, intervals, idmap))
        self.write(f"{rel}/strategy.json", build_strategy(meta, stints, pit, rc, idmap, ids.parse_utc(s["date_start"])))
        self.write(f"{rel}/race-control.json", build_race_control(meta, rc, idmap))
        # summary last: its presence (with final: true) marks the session complete.
        first_publish = not (self.out / rel / "summary.json").exists()
        self.write(f"{rel}/summary.json", summary)
        if first_publish and rel not in self.lag:
            self.lag[rel] = SessionLag(session_end=session_end(s, rc), first_published_at=self.clock())
            self.lag_changed = True


def _iso(epoch_ms: int) -> str:
    """OpenF1 date filter value."""
    return datetime.fromtimestamp(epoch_ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")


def session_end(session: dict[str, Any], race_control: list[dict[str, Any]]) -> datetime:
    """Last chequered flag (races overrun their slot, e.g. after a red flag), else the scheduled end."""
    flags = [ids.parse_utc(r["date"]) for r in race_control if (r.get("flag") or "").upper() == "CHEQUERED"]
    return max(flags) if flags else ids.parse_utc(session["date_end"])


def should_build_command(args: argparse.Namespace, now: datetime) -> int:
    season = read_json(args.out / str(args.year or now.year) / "season.json")
    manifest = read_json(args.out / "manifest.json") or {}
    last = manifest.get("lastFullBuildAt")
    decision, reason = should_build(now, season, ids.parse_utc(last) if last else None)
    log.info("should-build: %s (%s)", str(decision).lower(), reason)
    print(str(decision).lower())
    return 0


def should_poll_command(args: argparse.Namespace, now: datetime) -> int:
    """Prints `true <interval_s>` or `false 0`."""
    year = args.year or now.year
    season = read_json(args.out / str(year) / "season.json")
    decision = should_poll(now, season, unsettled_rounds(args.out, year, season))
    log.info("should-poll: %s every %ds (%s)", str(decision.poll).lower(), decision.interval_s, decision.reason)
    print(str(decision.poll).lower(), decision.interval_s)
    return 0


def unsettled_rounds(out: Path, year: int, season: dict[str, Any] | None) -> set[int]:
    """Rounds whose race or sprint summary is missing or provisional (classified from OpenF1 only)."""
    unsettled = set()
    for rnd in (season or {}).get("rounds", []):
        for s in rnd.get("sessions", []):
            if s["code"] in ("race", "sprint"):
                summary = read_json(out / str(year) / str(rnd["round"]) / s["code"] / "summary.json")
                if summary is None or summary.get("provisional", True):
                    unsettled.add(rnd["round"])
    return unsettled


def main(argv: list[str] | None = None, *, client: HttpClient | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(prog="f1data")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build static JSON for a season")
    b.add_argument("--year", type=int, required=True)
    b.add_argument("--round", type=int)
    b.add_argument("--session", choices=SESSION_CODES)
    b.add_argument("--force", action="store_true", help="rebuild sessions even if complete")
    b.add_argument("--offline", action="store_true", help="serve only from .cache/")
    b.add_argument("--out", type=Path, default=ROOT / "site" / "v1")
    b.add_argument("--cache", type=Path, default=ROOT / ".cache")
    b.add_argument("--lag-file", type=Path, help="publish-lag record (default: <out>/../meta/lag.json)")
    b.add_argument("--ttl-minutes", type=float, default=60, help="cache lifetime of provisional responses")
    b.add_argument("--transcripts", type=Path, default=ROOT / "transcripts", help="transcript store directory")
    b.add_argument("-v", "--verbose", action="store_true")
    sb = sub.add_parser("should-build", help="print true/false: should a scheduled run build now?")
    sb.add_argument("--year", type=int, help="season to check (default: current UTC year)")
    sb.add_argument("--out", type=Path, default=ROOT / "site" / "v1")
    sb.add_argument("-v", "--verbose", action="store_true")
    sp = sub.add_parser("should-poll", help="print `true <interval_s>` or `false 0`: should a run keep polling?")
    sp.add_argument("--year", type=int, help="season to check (default: current UTC year)")
    sp.add_argument("--out", type=Path, default=ROOT / "site" / "v1")
    sp.add_argument("-v", "--verbose", action="store_true")
    t = sub.add_parser("transcribe", help="transcribe published team radio on this Mac and push transcripts/")
    t.add_argument("--year", type=int, help="season (default: current UTC year)")
    t.add_argument("--budget-minutes", type=float, default=30, help="stop starting new clips after this long")
    t.add_argument("--model", default=transcribe.DEFAULT_MODEL, choices=sorted(transcribe.MODELS))
    t.add_argument(
        "--retranscribe-model", action="store_true", help="also redo entries made by a different model than --model"
    )
    t.add_argument("--require-ac", action="store_true", help="skip quietly when on battery power (launchd job)")
    t.add_argument("--no-push", action="store_true", help="commit in the worktree but don't push")
    t.add_argument("--worktree", type=Path, default=transcribe.CACHE / "transcripts-worktree")
    t.add_argument("--models-dir", type=Path, default=transcribe.CACHE / "whisper")
    t.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    stamp = "%(asctime)s " if args.command == "transcribe" else ""
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format=stamp + "%(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command == "transcribe":
        args.year = args.year or (now or datetime.now(UTC)).year
        return transcribe.main(args, ROOT)
    if args.command == "should-build":
        return should_build_command(args, now or datetime.now(UTC))
    if args.command == "should-poll":
        return should_poll_command(args, now or datetime.now(UTC))
    http = client or HttpClient(args.cache, offline=args.offline, ttl_s=args.ttl_minutes * 60)
    lag_file = args.lag_file or args.out.parent / "meta" / "lag.json"
    clock = (lambda: now) if now else (lambda: datetime.now(UTC))
    build = Build(http, args.out, args.year, now or datetime.now(UTC), args.force, lag_file, clock, args.transcripts)
    build.run(args.round, args.session)
    if build.failures:
        return 1
    return EXIT_LOCKED if build.locked else 0


if __name__ == "__main__":
    sys.exit(main())
