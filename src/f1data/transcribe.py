"""`f1data transcribe`: runs on the owner's Mac, never in Actions (F1's CDN answers runners with 403).

Finds clips in the published radio.json files without a store entry, downloads each MP3 to a temp dir, transcribes
it with whisper.cpp (Metal, pinned version) and writes the entry to `transcripts/{year}.json` after every clip. The
store lives in its own git worktree on origin/main, so the owner's working copy is never touched; only `transcripts/`
is committed and pushed. Every build merges the store into radio.json. Idempotent and safe to interrupt: the next run
picks up the entries already written and the clips still missing."""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from f1data import transcripts

log = logging.getLogger("f1data.transcribe")

DATA_URL = "https://shreyansh-tripathi.github.io/f1-data/v1/"
CACHE = Path.home() / ".cache" / "f1data"
WHISPER_VERSION = "1.9.6"  # Homebrew `whisper.cpp`, held with `brew pin whisper.cpp`
MODELS = {  # ggml model -> SHA-256 (huggingface.co/ggerganov/whisper.cpp)
    "medium.en": "cc37e93478338ec7700281a7ac30a10128929eb8f427dda2e865faa8f6da4356",
}
DEFAULT_MODEL = "medium.en"
DOWNLOAD_SPACING_S = 1.0
USER_AGENT = "f1data-transcribe (personal, non-commercial; github.com/Shreyansh-Tripathi/f1-data)"

# ------------------------------------------------------------------ hallucination post-filter

PHANTOMS = {"you", "thank you", "thanks", "thanks for watching", "thank you for watching", "bye"}
_ANNOTATION = re.compile(r"\[[^\]]*\]|\([^)]*\)|♪+")  # [BLANK_AUDIO], (buzzing), (music), ♪♪
_WORD = re.compile(r"[\w']+")


def clean(text: str, duration_s: float | None) -> str | None:
    """whisper's output, or None when it holds no usable speech: empty, only bracketed annotations, a known phantom
    phrase, a phrase of 3+ words repeated 3+ times in a row, or a lone word on a clip under 1.5 s (near-silent clips
    come back as "you", "So", "Okay")."""
    text = " ".join(_ANNOTATION.sub(" ", text).split())
    words = [w.lower() for w in _WORD.findall(text)]
    if not words:
        return None
    if " ".join(words) in PHANTOMS or " ".join(words[:2]) == "subtitles by":
        return None
    if len(words) == 1 and duration_s is not None and duration_s < 1.5:
        return None
    if _repeats(words):
        return None
    return text


def _repeats(words: list[str], min_len: int = 3, times: int = 3) -> bool:
    for n in range(min_len, len(words) // times + 1):
        for i in range(len(words) - n * times + 1):
            phrase = words[i : i + n]
            if all(words[i + k * n : i + (k + 1) * n] == phrase for k in range(1, times)):
                return True
    return False


# ------------------------------------------------------------------ preconditions


def on_ac_power(run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> bool:
    """`pmset -g batt` starts with "Now drawing from 'AC Power'" (or 'Battery Power'). A Mac without pmset output
    counts as on AC."""
    try:
        out = run(["pmset", "-g", "batt"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return True
    return "'Battery Power'" not in out.splitlines()[0] if out else True


def whisper_version(run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> str | None:
    """`brew list --versions whisper.cpp` → "whisper.cpp 1.9.6"."""
    try:
        out = run(["brew", "list", "--versions", "whisper.cpp"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    parts = out.split()
    return parts[-1] if parts else None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def single_instance(path: Path) -> Iterator[bool]:
    """Yields False when another run holds the lock (launchd may start one while a manual run is going)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------------------ git: the store's own worktree


@dataclass
class StoreRepo:
    """A detached worktree of `repo` at origin/main, holding only what this command writes."""

    repo: Path
    path: Path
    remote: str = "origin"
    branch: str = "main"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd or self.path, capture_output=True, text=True, check=True
        ).stdout.strip()

    def store_file(self, year: int) -> Path:
        return transcripts.store_path(self.path / "transcripts", year)

    def sync(self, year: int) -> dict[str, Any]:
        """Moves the worktree to the remote's latest main and returns the store, keeping entries written locally
        but not yet pushed (an interrupted run). The store is plain JSON, so this merges instead of rebasing."""
        self.git("fetch", "--quiet", self.remote, self.branch, cwd=self.repo)
        target = f"{self.remote}/{self.branch}"
        local = {"updatedAt": None, "clips": {}}
        if (self.path / ".git").exists():
            local = transcripts.load(self.store_file(year))
            self.git("reset", "--quiet", "--hard", target)
        else:
            self.git("worktree", "prune", cwd=self.repo)
            self.git("worktree", "add", "--quiet", "--detach", str(self.path), target, cwd=self.repo)
        store = transcripts.load(self.store_file(year))
        merged = merge(store, local)
        if merged != store:
            transcripts.save(self.store_file(year), merged)
        return merged

    def commit(self, year: int, message: str) -> bool:
        """Commits `transcripts/` only; False when nothing changed."""
        self.git("add", "--", "transcripts/")
        if subprocess.run(["git", "diff", "--cached", "--quiet", "--", "transcripts/"], cwd=self.path).returncode == 0:
            return False
        self.git("commit", "--quiet", "-m", message, "--", "transcripts/")
        return True

    def push(self, year: int, message: str) -> bool:
        """Commits and pushes; after a rejection (main moved), syncs, commits again and retries once."""
        if not self.commit(year, message):
            return False
        try:
            self.git("push", "--quiet", self.remote, f"HEAD:{self.branch}")
        except subprocess.CalledProcessError:
            log.info("push rejected; merging with the latest main and retrying once")
            self.sync(year)
            self.commit(year, message)
            self.git("push", "--quiet", self.remote, f"HEAD:{self.branch}")
        return True


def merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """`base` plus `extra`'s entries; for a clip in both, the later `transcribedAt` wins."""
    clips = dict(base["clips"])
    for url, entry in extra["clips"].items():
        if url not in clips or entry["transcribedAt"] > clips[url]["transcribedAt"]:
            clips[url] = entry
    stamps = [s for s in (base["updatedAt"], extra["updatedAt"]) if s]
    return {"updatedAt": max(stamps) if stamps else None, "clips": clips}


# ------------------------------------------------------------------ work


@dataclass(frozen=True)
class Clip:
    url: str
    session: str  # "2026/20/race"
    start: str  # the session's startUtc, for newest-first order


def published_clips(get_json: Callable[[str], Any], year: int, data_url: str = DATA_URL) -> list[Clip]:
    """Every clip in the season's published radio.json files, newest session first, clips in time order."""
    manifest = get_json(data_url + "manifest.json")
    paths = sorted(p for p in manifest["files"] if p.startswith(f"{year}/") and p.endswith("/radio.json"))
    sessions = []
    for path in paths:
        radio = get_json(data_url + path)
        sessions.append((radio["startUtc"], path.removesuffix("/radio.json"), radio["clips"]))
    sessions.sort(key=lambda s: s[0], reverse=True)
    return [Clip(c["recordingUrl"], name, start) for start, name, clips in sessions for c in clips]


def pending(clips: list[Clip], store: dict[str, Any], model: str, retranscribe_model: bool) -> list[Clip]:
    """Clips without a store entry; with `retranscribe_model`, also those transcribed by a different model."""
    out = []
    for clip in clips:
        entry = store["clips"].get(clip.url)
        if entry is None or (retranscribe_model and entry.get("model") != model):
            out.append(clip)
    return out


def fetch_json(client: httpx.Client, url: str, *, sleep: Callable[[float], None] = time.sleep) -> Any:
    """A Pages file, retried twice (2 s, then 4 s) on network errors and 5xx."""
    for attempt in range(3):
        try:
            r = client.get(url)
            if r.status_code < 500 or attempt == 2:
                r.raise_for_status()
                return r.json()
        except httpx.TransportError:
            if attempt == 2:
                raise
        sleep(2 ** (attempt + 1))
    raise AssertionError("unreachable")


_DURATION = re.compile(r"\(\d+ samples, ([\d.]+) sec\)")


def whisper(audio: Path, model_path: Path) -> tuple[str, float | None]:
    """whisper-cli with Metal and the hallucination guard: a no-speech threshold of 0.6 and suppressed non-speech
    tokens. Returns the text and the clip duration from whisper's log."""
    threads = str(min(8, os.cpu_count() or 4))
    args = ["whisper-cli", "-m", str(model_path), "-f", str(audio), "-nt", "-t", threads, "-nth", "0.6", "-sns"]
    p = subprocess.run(args, capture_output=True, text=True, check=True)
    m = _DURATION.search(p.stderr)
    return " ".join(p.stdout.split()), float(m.group(1)) if m else None


@dataclass
class Downloader:
    """Polite MP3 downloads: one at a time, `spacing` seconds apart, retried on network errors and 5xx."""

    client: httpx.Client
    spacing: float = DOWNLOAD_SPACING_S
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _last: float = field(default=float("-inf"), init=False)

    def __call__(self, url: str, dest: Path) -> None:
        for attempt in range(3):
            wait = self._last + self.spacing - self.clock()
            if wait > 0:
                self.sleep(wait)
            self._last = self.clock()
            try:
                r = self.client.get(url)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                self.sleep(2 ** (attempt + 1))
                continue
            if r.status_code >= 500 and attempt < 2:
                self.sleep(2 ** (attempt + 1))
                continue
            r.raise_for_status()
            dest.write_bytes(r.content)
            return


@dataclass
class Result:
    done: int = 0
    no_speech: int = 0
    failed: int = 0
    left: int = 0


def run(
    todo: list[Clip],
    store: dict[str, Any],
    store_file: Path,
    *,
    model: str,
    download: Callable[[str, Path], None],
    transcribe: Callable[[Path], tuple[str, float | None]],
    budget_s: float,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Result:
    """Transcribes `todo` in order until the budget runs out. Each entry is saved as soon as it exists; each MP3
    lives in a temp dir outside the repo and is deleted right after use. A failed clip gets no entry, so the next
    run retries it."""
    result = Result()
    start = clock()
    with tempfile.TemporaryDirectory(prefix="f1data-radio-") as tmp:
        for i, clip in enumerate(todo):
            if clock() - start >= budget_s:
                result.left = len(todo) - i
                log.info("time budget reached; %d clips left for the next run", result.left)
                break
            audio = Path(tmp) / "clip.mp3"
            try:
                download(clip.url, audio)
                text, duration = transcribe(audio)
            except (httpx.HTTPError, subprocess.CalledProcessError, OSError) as exc:
                result.failed += 1
                log.warning("failed %s: %s", clip.url, exc)
                continue
            finally:
                audio.unlink(missing_ok=True)
            transcript = clean(text, duration)
            transcripts.put(store, clip.url, transcript, model, now())
            transcripts.save(store_file, store)
            result.done += 1
            result.no_speech += transcript is None
            log.debug("%s %s: %r", clip.session, clip.url.rsplit("/", 1)[-1], transcript)
    return result


def main(args: Any, root: Path) -> int:
    """Exit 0 also when skipped (on battery, another run going): launchd should not treat that as a failure."""
    if args.require_ac and not on_ac_power():
        log.info("on battery power; skipping this run")
        return 0
    with single_instance(CACHE / "transcribe.lock") as acquired:
        if not acquired:
            log.info("another transcribe run is in progress; skipping")
            return 0
        return _locked(args, root)


def _locked(args: Any, root: Path) -> int:
    started = time.monotonic()
    model = args.model
    if model not in MODELS:
        log.error("unknown model %s (known: %s)", model, ", ".join(MODELS))
        return 2
    version = whisper_version()
    if version != WHISPER_VERSION:
        log.error("whisper.cpp %s installed, %s required (brew install whisper.cpp; brew pin whisper.cpp)",
                  version, WHISPER_VERSION)  # fmt: skip
        return 2
    model_path = args.models_dir / f"ggml-{model}.bin"
    if not model_path.exists() or sha256(model_path) != MODELS[model]:
        log.error("model %s missing or its SHA-256 doesn't match", model_path)
        return 2

    repo = StoreRepo(root, args.worktree)
    store = repo.sync(args.year)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True) as client:
        try:
            clips = published_clips(lambda url: fetch_json(client, url), args.year)
        except httpx.HTTPError as exc:
            # Nothing written yet; the next run tries again.
            log.error("could not read the published radio files: %s", exc)
            return 1
        todo = pending(clips, store, model, args.retranscribe_model)
        log.info("%d clips published, %d to transcribe with %s", len(clips), len(todo), model)
        result = run(
            todo,
            store,
            repo.store_file(args.year),
            model=model,
            download=Downloader(client),
            transcribe=lambda audio: whisper(audio, model_path),
            budget_s=args.budget_minutes * 60,
        )
    message = f"transcripts: {args.year}, {result.done} clips ({model})"
    if args.no_push:
        repo.commit(args.year, message)
        pushed = "committed, not pushed"
    else:
        pushed = "pushed" if repo.push(args.year, message) else "nothing to push"
    log.info(
        "done: %d transcribed (%d no speech), %d failed, %d left; %s; %.0f s",
        result.done, result.no_speech, result.failed, result.left, pushed, time.monotonic() - started,
    )  # fmt: skip
    return 0
