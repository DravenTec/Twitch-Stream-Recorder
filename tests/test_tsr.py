import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tsr as tsr_module

NOW = datetime.datetime(2026, 11, 17, 20, 15, 30)
PREFIX = "streamer - 2026-11-17 20h15m30s - "

STUB = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(sys.argv) + "\\n")
out = sys.argv[-1]
mode = os.environ.get("STUB_MODE", "ok")
if mode != "nofile":
    with open(out, "wb") as f:
        f.write(b"" if mode == "empty" else b"data")
sys.exit(1 if mode in ("fail", "nofile") else 0)
"""


@pytest.fixture
def rec(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TSR_"):
            monkeypatch.delenv(name)
    stub = tmp_path / "stub"
    stub.write_text(STUB)
    stub.chmod(0o755)
    monkeypatch.setenv("TSR_CONFIG", str(tmp_path / "no-config"))
    monkeypatch.setenv("TSR_ROOT_PATH", str(tmp_path))
    monkeypatch.setenv("TSR_FFMPEG", str(stub))
    monkeypatch.setenv("TSR_STREAMLINK", str(stub))
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "argv.log"))
    monkeypatch.setattr(tsr_module.time, "sleep", lambda seconds: None)
    recorder = tsr_module.TwitchStreamRecorder()
    recorder.username = "streamer"
    recorder.recorded_path = str(tmp_path / "recorded" / "streamer")
    recorder.processed_path = str(tmp_path / "processed" / "streamer")
    os.makedirs(recorder.recorded_path)
    os.makedirs(recorder.processed_path)
    yield recorder
    recorder.executor.shutdown(wait=True)


def stub_calls(tmp_path):
    log = tmp_path / "argv.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def record(rec, name, content=b"ts"):
    path = os.path.join(rec.recorded_path, name)
    with open(path, "wb") as f:
        f.write(content)
    return path


def processed(rec):
    return sorted(os.listdir(rec.processed_path))


# --- build_filename -------------------------------------------------------

def test_build_filename_long_ascii_title_keeps_suffix(rec):
    name = rec.build_filename("streamer10", "A" * 140, "best", NOW)
    assert name.startswith("streamer10 - 2026-11-17 20h15m30s - AAAA")
    assert name.endswith("_best.ts")
    assert len(name.encode()) <= 240


def test_build_filename_short_title_is_not_touched(rec):
    assert rec.build_filename("streamer", "Mein Stream", "high", NOW) == PREFIX + "Mein Stream_high.ts"


def test_build_filename_counts_bytes_and_cuts_at_character_boundary(rec):
    name = rec.build_filename("streamer", "漢" * 140, "best", NOW)
    assert len(name.encode()) <= 240
    assert name.endswith("_best.ts")
    title = name[len(PREFIX):-len("_best.ts")]
    assert title and set(title) == {"漢"}
    # the next character would no longer fit
    assert len(name.encode()) + len("漢".encode()) > 240


def test_build_filename_audio_only_suffix(rec):
    assert rec.build_filename("streamer", "Talk", "audio_only", NOW) == PREFIX + "Talk_audioonly.ts"


def test_build_filename_quality_suffix_inside_title_is_harmless(rec):
    name = rec.build_filename("longstreamername1", "A" * 124 + "_audioonly.ts" + "xxx", "best", NOW)
    assert name.endswith("_best.ts")
    assert rec.get_quality_from_filename(name)[0] == "best"


def test_build_filename_never_shortens_username(rec):
    username = "u" * 25
    name = rec.build_filename(username, "T" * 400, "mobile", NOW)
    assert name.startswith(username + " - ")
    assert name.endswith("_mobile.ts")
    assert len(name.encode()) == 240


def test_build_filename_sanitizes_title(rec):
    name = rec.build_filename("streamer", "a/b\\c:d  e\n!?", "best", NOW)
    assert name == PREFIX + "abcd e_best.ts"


def test_build_filename_empty_title(rec):
    assert rec.build_filename("streamer", "", "best", NOW) == PREFIX + "_best.ts"


def test_build_filename_no_trailing_space_before_suffix(rec):
    budget = 240 - len(PREFIX) - len("_best.ts")
    name = rec.build_filename("streamer", "A" * (budget - 1) + " BBB", "best", NOW)
    assert name == PREFIX + "A" * (budget - 1) + "_best.ts"


# --- quality / suffix helpers ---------------------------------------------

@pytest.mark.parametrize("filename, quality, cleaned", [
    ("a_best.ts", "best", "a.ts"),
    ("a_audioonly.ts", "audio_only", "a.ts"),
    ("a_mobile.ts", "mobile", "a.ts"),
    ("a.ts", "best", "a.ts"),
    ("a_bes", "best", "a_bes"),
    ("a_audioonly.ts_best.ts", "best", "a_audioonly.ts.ts"),
])
def test_get_quality_from_filename(rec, filename, quality, cleaned):
    assert rec.get_quality_from_filename(filename) == (quality, cleaned)


def test_replace_ts_suffix(rec):
    assert rec.replace_ts_suffix("a.ts.b.ts", ".mp4") == "a.ts.b.mp4"
    assert rec.replace_ts_suffix("a_bes", ".mp4") == "a_bes.mp4"


# --- post-processing with a stub ffmpeg -----------------------------------

@pytest.mark.parametrize("quality, audio, savefile, expected", [
    ("best", "", "yes", ["x.mp4"]),
    ("best", "", "no", ["x.mp4"]),
    ("best", "mp3", "yes", ["x.mp3", "x.mp4"]),
    ("best", "mp3", "no", ["x.mp3"]),
    ("best", "ogg", "yes", ["x.mp4", "x.ogg"]),
    ("best", "ogg", "no", ["x.ogg"]),
    ("best", "aac", "yes", ["x.aac", "x.mp4"]),
    ("best", "aac", "no", ["x.aac"]),
    ("audio_only", "", "yes", ["x.aac"]),
    ("audio_only", "", "no", ["x.aac"]),
    ("audio_only", "mp3", "yes", ["x.aac", "x.mp3"]),
    ("audio_only", "mp3", "no", ["x.mp3"]),
    ("audio_only", "ogg", "yes", ["x.aac", "x.ogg"]),
    ("audio_only", "ogg", "no", ["x.ogg"]),
    ("audio_only", "aac", "yes", ["x.aac"]),
    ("audio_only", "aac", "no", ["x.aac"]),
])
def test_postprocessing_matrix(rec, quality, audio, savefile, expected):
    rec.audio, rec.savefile = audio, savefile
    name = f"x{rec.quality_suffix(quality)}.ts"
    path = record(rec, name)
    rec.fix_video_file(path, name, quality)
    assert processed(rec) == sorted(expected)
    assert not os.path.exists(path)


def test_given_quality_wins_over_filename(rec):
    path = record(rec, "x_audioonly.ts")
    rec.fix_video_file(path, "x_audioonly.ts", "best")
    assert processed(rec) == ["x_audioonly.mp4"]


def test_startup_scan_reads_quality_from_filename(rec):
    path = record(rec, "x_audioonly.ts")
    rec.fix_video_file(path, "x_audioonly.ts")
    assert processed(rec) == ["x.aac"]


def test_legacy_file_without_ts_extension_is_processed(rec):
    path = record(rec, "streamer - old title_bes")
    rec.fix_video_file(path, "streamer - old title_bes")
    assert processed(rec) == ["streamer - old title_bes.mp4"]
    assert not os.path.exists(path)


@pytest.mark.parametrize("audio", ["mp3", "ogg", "aac"])
def test_audio_conversion_drops_video(rec, tmp_path, audio):
    rec.audio, rec.savefile = audio, "no"
    path = record(rec, "x_best.ts")
    rec.fix_video_file(path, "x_best.ts", "best")
    (argv,) = stub_calls(tmp_path)
    assert "-vn" in argv
    assert argv[-1] == os.path.join(rec.processed_path, f"x.part.{audio}")


def test_ffmpeg_failure_keeps_source_and_leaves_nothing_behind(rec, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "fail")
    path = record(rec, "x_best.ts")
    rec.fix_video_file(path, "x_best.ts", "best")
    assert processed(rec) == []
    assert os.path.exists(path)


def test_ffmpeg_failure_does_not_touch_existing_target(rec, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "fail")
    target = os.path.join(rec.processed_path, "x.mp4")
    with open(target, "w") as f:
        f.write("earlier result")
    path = record(rec, "x_best.ts")
    rec.fix_video_file(path, "x_best.ts", "best")
    assert processed(rec) == ["x.mp4"]
    assert open(target).read() == "earlier result"


def test_ffmpeg_raises_on_failure(rec, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "fail")
    path = record(rec, "x.ts")
    with pytest.raises(subprocess.CalledProcessError):
        rec._ffmpeg(path, os.path.join(rec.processed_path, "x.mp4"), "-c", "copy")
    assert processed(rec) == []


def test_ffmpeg_replaces_symlink_instead_of_following_it(rec, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    target = os.path.join(rec.processed_path, "x.mp4")
    os.symlink(victim, target)
    path = record(rec, "x.ts")
    rec._ffmpeg(path, target, "-c", "copy")
    assert not os.path.islink(target)
    assert victim.read_text() == "untouched"


def test_ffmpeg_target_with_dots_in_title(rec, tmp_path):
    path = record(rec, "x.ts")
    rec._ffmpeg(path, os.path.join(rec.processed_path, "v1.2 final.mp4"), "-c", "copy")
    assert stub_calls(tmp_path)[0][-1].endswith("v1.2 final.part.mp4")
    assert processed(rec) == ["v1.2 final.mp4"]


def test_empty_recording_is_removed_without_ffmpeg(rec, tmp_path):
    path = record(rec, "x_best.ts", b"")
    rec.fix_video_file(path, "x_best.ts", "best")
    assert not os.path.exists(path)
    assert processed(rec) == []
    assert stub_calls(tmp_path) == []


# --- recording loop -------------------------------------------------------

def live(rec, monkeypatch, **stream):
    monkeypatch.setattr(rec, "check_user", lambda: (0, {"data": [dict(type="live", **stream)]}))
    rec.loopcheck()
    rec.executor.shutdown(wait=True)


def test_quoted_streamlink_argument_stays_one_argument(rec, tmp_path, monkeypatch):
    rec.streamlink_arg = '--twitch-api-header "Authorization=OAuth abc" --retry-open 2'
    live(rec, monkeypatch, title="t")
    argv = stub_calls(tmp_path)[0]
    assert argv[1:5] == ["--twitch-api-header", "Authorization=OAuth abc", "--retry-open", "2"]


@pytest.mark.parametrize("quality, cap", [
    ("high", ">720p60"), ("medium", ">480p60"), ("low", ">360p60"), ("mobile", ">160p60"),
])
def test_capped_quality_arguments(rec, tmp_path, monkeypatch, quality, cap):
    rec.quality = quality
    live(rec, monkeypatch, title="t")
    argv = stub_calls(tmp_path)[0]
    assert argv[argv.index("--stream-sorting-excludes") + 1] == cap
    assert argv[argv.index("--default-stream") + 1] == "best,best-unfiltered"
    assert argv[-1].endswith(f"_{quality}.ts")


@pytest.mark.parametrize("quality", ["best", "audio_only"])
def test_uncapped_quality_arguments(rec, tmp_path, monkeypatch, quality):
    rec.quality = quality
    live(rec, monkeypatch, title="t")
    argv = stub_calls(tmp_path)[0]
    assert "--stream-sorting-excludes" not in argv
    assert argv[argv.index("--default-stream") + 1] == quality


def test_recording_is_postprocessed_with_its_quality(rec, monkeypatch):
    live(rec, monkeypatch, title="A" * 124 + "_audioonly.ts" + "xxx")
    assert os.listdir(rec.recorded_path) == []
    (result,) = processed(rec)
    assert result.endswith(".mp4")


def test_missing_title_still_records(rec, monkeypatch):
    live(rec, monkeypatch)
    (result,) = processed(rec)
    assert result.startswith("streamer - ") and result.endswith(".mp4")


def test_empty_recording_after_failed_streamlink_is_removed(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "empty")
    live(rec, monkeypatch, title="t")
    assert os.listdir(rec.recorded_path) == []
    assert processed(rec) == []
    assert len(stub_calls(tmp_path)) == 1


# --- real ffmpeg ----------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed")


def codec_types(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
        check=True, capture_output=True, text=True).stdout
    return sorted(line.strip(",") for line in out.split())


@pytest.fixture(scope="session")
def sample_ts(tmp_path_factory):
    path = tmp_path_factory.mktemp("sample") / "sample.ts"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg2video", "-c:a", "aac",
         "-f", "mpegts", str(path)], check=True)
    return path


@pytest.fixture
def real(rec):
    rec.ffmpeg_path = "ffmpeg"
    return rec


@needs_ffmpeg
@pytest.mark.parametrize("audio", ["mp3", "ogg", "aac"])
def test_real_audio_conversion_of_video_recording_has_no_video(real, sample_ts, audio):
    real.audio = audio
    path = record(real, "x_best.ts", sample_ts.read_bytes())
    real.fix_video_file(path, "x_best.ts", "best")
    assert processed(real) == sorted([f"x.{audio}", "x.mp4"])
    assert codec_types(os.path.join(real.processed_path, f"x.{audio}")) == ["audio"]
    assert codec_types(os.path.join(real.processed_path, "x.mp4")) == ["audio", "video"]


@needs_ffmpeg
def test_real_ffmpeg_broken_input_leaves_nothing_behind(real):
    path = record(real, "x_best.ts", b"this is not a transport stream" * 100)
    real.fix_video_file(path, "x_best.ts", "best")
    assert processed(real) == []
    assert os.path.exists(path)
