"""`f1data transcribe`: post-filter, work selection, the clip loop with a fake whisper, and the store worktree
against temporary git repos (no network, no audio)."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from f1data import transcribe, transcripts
from f1data.transcribe import Clip, Downloader, StoreRepo, clean, merge, pending, published_clips


@pytest.mark.parametrize(
    ("text", "duration", "expected"),
    [
        ("Box, box. Box this lap.", 3.0, "Box, box. Box this lap."),
        ("", 2.0, None),
        ("[BLANK_AUDIO]", 1.0, None),
        ("(clippers buzzing)", 1.2, None),
        ("♪♪", 1.0, None),
        ("(music) [BLANK_AUDIO] ♪", 4.0, None),
        ("you", 4.0, None),
        ("Thank you.", 4.0, None),
        ("Thanks for watching!", 6.0, None),
        ("Subtitles by the Amara.org community", 3.0, None),
        ("So", 1.0, None),  # a lone word on a near-silent clip
        ("Okay.", 1.4, None),
        ("Copy.", 1.6, "Copy."),  # long enough to be a real reply
        ("Copy.", None, "Copy."),
        ("[BLANK_AUDIO] Yeah, copy that.", 3.0, "Yeah, copy that."),
        ("go go go push push push now now now", 5.0, "go go go push push push now now now"),
        ("we are checking we are checking we are checking", 5.0, None),
        ("Good job mate. Good job mate. Good job mate. P3.", 6.0, None),
        ("Good job, good job. Great stuff.", 4.0, "Good job, good job. Great stuff."),
    ],
)
def test_post_filter(text, duration, expected):
    assert clean(text, duration) == expected


def completed(stdout: str):
    return lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=stdout, stderr="")


def test_ac_power():
    assert transcribe.on_ac_power(completed("Now drawing from 'AC Power'\n -InternalBattery-0 80%\n"))
    assert not transcribe.on_ac_power(completed("Now drawing from 'Battery Power'\n -InternalBattery-0 80%\n"))
    assert transcribe.on_ac_power(completed("Now drawing from 'AC Power'\n"))  # desktop Mac, no battery


def test_whisper_version():
    assert transcribe.whisper_version(completed("whisper.cpp 1.9.6\n")) == "1.9.6"
    assert transcribe.whisper_version(completed("")) is None


def entry(model: str, at: str = "2026-11-29T08:00:00Z") -> dict:
    return {"transcript": "x", "model": model, "transcribedAt": at}


def test_pending_and_retranscribe_by_model():
    clips = [Clip(u, "2026/20/race", "s") for u in "abc"]
    store = {"updatedAt": None, "clips": {"a": entry("medium.en"), "b": entry("base.en")}}
    assert [c.url for c in pending(clips, store, "medium.en", False)] == ["c"]
    assert [c.url for c in pending(clips, store, "medium.en", True)] == ["b", "c"]


def test_published_clips_newest_session_first():
    pages = {
        "manifest.json": {
            "files": {
                "2026/19/race/radio.json": {},
                "2026/20/q/radio.json": {},
                "2026/20/race/radio.json": {},
                "2026/20/race/summary.json": {},
                "2025/24/race/radio.json": {},
            }
        },
        "2026/19/race/radio.json": {"startUtc": "2026-10-26T20:00:00Z", "clips": [{"recordingUrl": "r19"}]},
        "2026/20/q/radio.json": {"startUtc": "2026-11-07T18:00:00Z", "clips": [{"recordingUrl": "q20"}]},
        "2026/20/race/radio.json": {
            "startUtc": "2026-11-08T17:00:00Z",
            "clips": [{"recordingUrl": "race20a"}, {"recordingUrl": "race20b"}],
        },
    }
    clips = published_clips(lambda url: pages[url.removeprefix("https://x/")], 2026, "https://x/")
    assert [c.url for c in clips] == ["race20a", "race20b", "q20", "r19"]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_run_saves_each_entry_deletes_audio_and_stops_at_the_budget(tmp_path):
    store_file = tmp_path / "transcripts" / "2026.json"
    store = transcripts.load(store_file)
    clips = [Clip(f"https://f1/{n}.mp3", "2026/20/race", "s") for n in ("ok", "broken", "silent", "late")]
    clock = Clock()
    audio_paths: list[Path] = []

    def download(url: str, dest: Path) -> None:
        if "broken" in url:
            raise httpx.HTTPStatusError("403", request=httpx.Request("GET", url), response=httpx.Response(403))
        assert not dest.exists()  # the previous clip's audio is already gone
        dest.write_bytes(b"ID3")
        audio_paths.append(dest)

    def whisper(audio: Path) -> tuple[str, float]:
        assert audio.read_bytes() == b"ID3"
        # Entries are on disk as soon as they exist: an interrupt here keeps the earlier ones.
        saved = transcripts.load(store_file)["clips"]
        assert set(saved) == [set(), {"https://f1/ok.mp3"}][len(audio_paths) - 1]
        clock.t += 700  # ~12 min per clip, so the 20 min budget ends before the fourth
        return ("Box, box.", 2.0) if len(audio_paths) == 1 else ("[BLANK_AUDIO]", 1.0)

    result = transcribe.run(
        clips,
        store,
        store_file,
        model="medium.en",
        download=download,
        transcribe=whisper,
        budget_s=20 * 60,
        clock=clock,
        now=lambda: datetime(2026, 11, 29, 8, tzinfo=UTC),
    )
    assert (result.done, result.no_speech, result.failed, result.left) == (2, 1, 1, 1)
    saved = transcripts.load(store_file)
    assert saved["clips"] == {
        "https://f1/ok.mp3": {"transcript": "Box, box.", "model": "medium.en", "transcribedAt": "2026-11-29T08:00:00Z"},
        "https://f1/silent.mp3": {"transcript": None, "model": "medium.en", "transcribedAt": "2026-11-29T08:00:00Z"},
    }
    assert all(not p.exists() and not p.parent.exists() for p in audio_paths)


def test_downloader_spaces_requests_and_retries_server_errors(tmp_path):
    calls: list[str] = []
    statuses = iter([503, 200, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(next(statuses), content=b"ID3")

    clock = Clock()
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        clock.t += s

    d = Downloader(httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleep, clock=clock)
    d("https://f1/a.mp3", tmp_path / "a.mp3")
    d("https://f1/b.mp3", tmp_path / "b.mp3")
    assert calls == ["https://f1/a.mp3", "https://f1/a.mp3", "https://f1/b.mp3"]
    assert sleeps == [2, 1.0]  # backoff after the 503; then the 1 s spacing (the backoff already spaced the retry)
    assert (tmp_path / "b.mp3").read_bytes() == b"ID3"

    d404 = Downloader(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))), sleep=sleep)
    with pytest.raises(httpx.HTTPStatusError):
        d404("https://f1/gone.mp3", tmp_path / "gone.mp3")


def test_pages_reads_are_retried_on_timeouts_and_5xx():
    answers = iter(["timeout", 502, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        a = next(answers)
        if a == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(a, json={"ok": True})

    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert transcribe.fetch_json(client, "https://x/manifest.json", sleep=sleeps.append) == {"ok": True}
    assert sleeps == [2, 4]

    gone = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    with pytest.raises(httpx.HTTPStatusError):
        transcribe.fetch_json(gone, "https://x/missing.json", sleep=sleeps.append)
    assert sleeps == [2, 4]  # a 404 is not retried


def test_single_instance(tmp_path):
    lock = tmp_path / "transcribe.lock"
    with transcribe.single_instance(lock) as first:
        assert first
        with transcribe.single_instance(lock) as second:
            assert not second
    with transcribe.single_instance(lock) as again:
        assert again


def test_merge_keeps_the_later_entry():
    a = {"updatedAt": "2026-11-29T08:00:00Z", "clips": {"x": entry("base.en", "2026-11-29T08:00:00Z")}}
    b = {
        "updatedAt": "2026-11-29T09:00:00Z",
        "clips": {"x": entry("medium.en", "2026-11-29T09:00:00Z"), "y": entry("m")},
    }
    merged = merge(a, b)
    assert merged["clips"]["x"]["model"] == "medium.en" and set(merged["clips"]) == {"x", "y"}
    assert merged["updatedAt"] == "2026-11-29T09:00:00Z"
    assert merge(b, a)["clips"]["x"]["model"] == "medium.en"


# ------------------------------------------------------------------ git


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repos(tmp_path):
    """A bare origin, the owner's clone with uncommitted work on another branch, and a second clone."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
    owner = tmp_path / "owner"
    git(tmp_path, "clone", "--quiet", str(origin), str(owner))
    git(owner, "config", "user.email", "t@example.com")
    git(owner, "config", "user.name", "t")
    (owner / "README.md").write_text("hi\n")
    git(owner, "add", "README.md")
    git(owner, "commit", "--quiet", "-m", "init")
    git(owner, "push", "--quiet", "origin", "main")
    git(owner, "switch", "--quiet", "-c", "feature")
    (owner / "README.md").write_text("work in progress\n")
    (owner / "transcripts").mkdir()
    (owner / "transcripts" / "scratch.txt").write_text("untracked\n")
    return origin, owner, tmp_path / "worktree"


def put(store_file: Path, store: dict, url: str, hour: int) -> None:
    transcripts.put(store, url, "Box.", "medium.en", datetime(2026, 11, 29, tzinfo=UTC) + timedelta(hours=hour))
    transcripts.save(store_file, store)


def test_store_worktree_commits_only_transcripts_and_leaves_the_owner_alone(repos):
    origin, owner, path = repos
    repo = StoreRepo(owner, path)
    store = repo.sync(2026)
    assert store == {"updatedAt": None, "clips": {}}
    (path / "stray.mp3").write_bytes(b"ID3")  # never committed, even inside the worktree
    put(repo.store_file(2026), store, "https://f1/a.mp3", 1)
    assert repo.push(2026, "transcripts: 2026, 1 clips (medium.en)")

    changed = git(origin, "show", "--name-only", "--format=", "main")
    assert changed == "transcripts/2026.json"
    assert "Co-Authored-By" not in git(origin, "log", "-1", "--format=%B", "main")
    assert json.loads(git(origin, "show", "main:transcripts/2026.json"))["clips"]["https://f1/a.mp3"]
    # The owner's checkout: same branch, same uncommitted work.
    assert git(owner, "branch", "--show-current") == "feature"
    assert (owner / "README.md").read_text() == "work in progress\n"
    assert git(owner, "status", "--porcelain") == "M README.md\n?? transcripts/"
    assert not repo.push(2026, "nothing new")


def test_an_interrupted_run_keeps_its_entries_and_a_moved_main_is_merged(repos, tmp_path):
    origin, owner, path = repos
    repo = StoreRepo(owner, path)
    store = repo.sync(2026)
    put(repo.store_file(2026), store, "https://f1/a.mp3", 1)  # written, then the run was interrupted

    # Meanwhile main moves (another commit lands).
    other = tmp_path / "other"
    git(tmp_path, "clone", "--quiet", str(origin), str(other))
    git(other, "config", "user.email", "t@example.com")
    git(other, "config", "user.name", "t")
    (other / "code.py").write_text("x = 1\n")
    git(other, "add", "code.py")
    git(other, "commit", "--quiet", "-m", "code")
    git(other, "push", "--quiet", "origin", "main")

    store = repo.sync(2026)  # next run
    assert set(store["clips"]) == {"https://f1/a.mp3"}
    put(repo.store_file(2026), store, "https://f1/b.mp3", 2)

    # Main moves again before the push: the push is rejected, merged and retried.
    (other / "code.py").write_text("x = 2\n")
    git(other, "commit", "--quiet", "-am", "more code")
    git(other, "push", "--quiet", "origin", "main")
    assert repo.push(2026, "transcripts: 2026, 2 clips (medium.en)")
    pushed = json.loads(git(origin, "show", "main:transcripts/2026.json"))
    assert set(pushed["clips"]) == {"https://f1/a.mp3", "https://f1/b.mp3"}
    assert git(origin, "show", "main:code.py") == "x = 2"
    assert git(origin, "show", "--name-only", "--format=", "main") == "transcripts/2026.json"
