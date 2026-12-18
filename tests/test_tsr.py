import concurrent.futures
import datetime
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tsr as tsr_module

REAL_SLEEP = tsr_module.TwitchStreamRecorder.sleep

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

# Answers come from a JSON list of [returncode, stdout, seconds to hang];
# every call takes the next entry, the last one repeats.
TWITCH_STUB = f"""#!{sys.executable}
import json, os, sys, time
path = os.environ["TWITCH_ANSWERS"]
answers = json.load(open(path))
returncode, text, hang = answers[0]
if len(answers) > 1:
    json.dump(answers[1:], open(path, "w"))
time.sleep(hang)
sys.stdout.write(text)
sys.exit(returncode)
"""

USER_OK = [0, '{"data":[{"id":"1"}]}', 0]
OFFLINE = [0, '{"data":[]}', 0]
LIVE = [0, '{"data":[{"type":"live","title":"t"}]}', 0]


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
    twitch = tmp_path / "twitch"
    twitch.write_text(TWITCH_STUB)
    twitch.chmod(0o755)
    monkeypatch.setenv("TSR_TWITCH_CLI", str(twitch))
    monkeypatch.setenv("TWITCH_ANSWERS", str(tmp_path / "answers.json"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    recorder = tsr_module.TwitchStreamRecorder()
    recorder.sleeps = []
    # On the class: main() builds its own recorder in the cli tests.
    monkeypatch.setattr(tsr_module.TwitchStreamRecorder, "sleep", lambda self, seconds: recorder.sleeps.append(seconds))
    recorder.username = "streamer"
    recorder.recorded_path = str(tmp_path / "recorded" / "streamer")
    recorder.processed_path = str(tmp_path / "processed" / "streamer")
    os.makedirs(recorder.recorded_path)
    os.makedirs(recorder.processed_path)
    assert recorder.acquire_lock()
    yield recorder
    recorder.executor.shutdown(wait=True)
    recorder.lock_file.close()


def answers(tmp_path, *entries):
    (tmp_path / "answers.json").write_text(json.dumps(entries))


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
    ("best", "", True, ["x.mp4"]),
    ("best", "", False, ["x.mp4"]),
    ("best", "mp3", True, ["x.mp3", "x.mp4"]),
    ("best", "mp3", False, ["x.mp3"]),
    ("best", "ogg", True, ["x.mp4", "x.ogg"]),
    ("best", "ogg", False, ["x.ogg"]),
    ("best", "aac", True, ["x.aac", "x.mp4"]),
    ("best", "aac", False, ["x.aac"]),
    ("audio_only", "", True, ["x.aac"]),
    ("audio_only", "", False, ["x.aac"]),
    ("audio_only", "mp3", True, ["x.aac", "x.mp3"]),
    ("audio_only", "mp3", False, ["x.mp3"]),
    ("audio_only", "ogg", True, ["x.aac", "x.ogg"]),
    ("audio_only", "ogg", False, ["x.ogg"]),
    ("audio_only", "aac", True, ["x.aac"]),
    ("audio_only", "aac", False, ["x.aac"]),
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
    rec.audio, rec.savefile = audio, False
    path = record(rec, "x_best.ts")
    rec.fix_video_file(path, "x_best.ts", "best")
    (argv,) = stub_calls(tmp_path)
    assert "-vn" in argv
    assert argv[-1] == os.path.join(rec.processed_path, f".part.x.{audio}")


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
    assert stub_calls(tmp_path)[0][-1].endswith("/.part.v1.2 final.mp4")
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


# --- twitch-cli answers ---------------------------------------------------

@pytest.mark.parametrize("text, status", [
    ('{"data":[{"type":"live","title":"t"}]}', tsr_module.STATUS_LIVE),
    ('{"data":[]}', tsr_module.STATUS_OFFLINE),
    ('{"data":[{"type":""}]}', tsr_module.STATUS_OFFLINE),
    ('{"error":"Unauthorized","status":401}', tsr_module.STATUS_ERROR),
    ('{"error":"Unauthorized","status":401,"data":[]}', tsr_module.STATUS_ERROR),
    ('{"data":null}', tsr_module.STATUS_ERROR),
    ('{"data":{}}', tsr_module.STATUS_ERROR),
    ('{}', tsr_module.STATUS_ERROR),
    ('[]', tsr_module.STATUS_ERROR),
    ('null', tsr_module.STATUS_ERROR),
    ('', tsr_module.STATUS_ERROR),
    ('<html>502</html>', tsr_module.STATUS_ERROR),
])
def test_parse_stream_status(text, status):
    assert tsr_module.parse_stream_status(text)[0] == status


@pytest.mark.parametrize("text, exists", [
    ('{"data":[{"id":"1"}]}', True),
    ('{"data":[]}', False),
    ('{"error":"Unauthorized","status":401}', None),
    ('{"data":[{"login":"x"}]}', None),
    ('{"data":null}', None),
    ('garbage', None),
    ('', None),
])
def test_parse_user_exists(text, exists):
    assert tsr_module.parse_user_exists(text) is exists


def test_error_json_in_stream_check_is_not_offline(rec, tmp_path, capsys):
    answers(tmp_path, [0, '{"error":"Unauthorized","status":401}', 0])
    rec.loopcheck()
    out = capsys.readouterr().out
    assert "Unauthorized" in out
    assert "offline" not in out
    assert rec.sleeps == [15]


def test_api_error_message_has_exit_code_and_stdout(rec, tmp_path, capsys):
    answers(tmp_path, [1, "Error: token " + "x" * 400, 0])
    assert rec.check_user() == (tsr_module.STATUS_ERROR, None)
    out = capsys.readouterr().out
    assert "exit code 1" in out
    assert "Error: token" in out
    assert "x" * 301 not in out


def test_hanging_twitch_cli_times_out(rec, tmp_path, capsys):
    rec.twitch_timeout = 0.5
    answers(tmp_path, [0, '{"data":[]}', 30])
    started = time.monotonic()
    assert rec.check_user() == (tsr_module.STATUS_ERROR, None)
    assert time.monotonic() - started < 10
    assert "timed out" in capsys.readouterr().out


def test_missing_twitch_cli_is_an_error_status(rec, tmp_path):
    rec.twitch_path = str(tmp_path / "missing")
    assert rec.check_user() == (tsr_module.STATUS_ERROR, None)


def test_usercheck_retries_until_the_api_answers(rec, tmp_path):
    answers(tmp_path, [1, "", 0], [0, "garbage", 0], [0, '{"error":"x","status":500}', 0], USER_OK)
    assert rec.wait_for_user() is True
    assert rec.sleeps == [15, 30, 60]
    assert rec.failures == 0


def test_usercheck_unknown_user(rec, tmp_path):
    answers(tmp_path, [0, '{"data":[]}', 0])
    assert rec.wait_for_user() is False
    assert rec.sleeps == []


# --- backoff --------------------------------------------------------------

def test_backoff_steps_and_reset(rec, tmp_path):
    answers(tmp_path, *[[1, "", 0]] * 7, OFFLINE, [1, "", 0])
    for _ in range(9):
        rec.loopcheck()
    assert rec.sleeps == [15, 30, 60, 120, 300, 300, 300, 15.0, 15]


def test_streamlink_without_recording_backs_off(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "nofile")
    answers(tmp_path, LIVE)
    for _ in range(3):
        rec.loopcheck()
    assert rec.sleeps == [15, 30, 60]
    monkeypatch.setenv("STUB_MODE", "ok")
    rec.loopcheck()
    assert rec.sleeps[-1] == rec.refresh
    assert rec.failures == 0


def test_empty_recording_counts_as_failure(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "empty")
    answers(tmp_path, LIVE)
    rec.loopcheck()
    rec.loopcheck()
    assert rec.sleeps == [15, 30]


# --- start checks, lock, startup scan -------------------------------------

@pytest.fixture
def cli(rec, tmp_path, monkeypatch):
    # main() builds its own recorder from the environment of the fixture.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "cli-state"))
    shutil.rmtree(tmp_path / "recorded")
    shutil.rmtree(tmp_path / "processed")
    return tmp_path


@pytest.mark.parametrize("username", ["../../victim", "foo&id=1", "", "a" * 26, "name\n", "strea mer"])
def test_invalid_username_is_a_usage_error(cli, username):
    assert tsr_module.main(["-u", username]) == 2
    assert not (cli / "recorded").exists()
    assert not (cli / "processed").exists()
    assert not (cli / "cli-state").exists()


def test_username_is_lowercased(cli):
    answers(cli, [0, '{"data":[]}', 0])
    assert tsr_module.main(["-u", "StreaMer_1"]) == 1
    assert (cli / "recorded" / "streamer_1").is_dir()


def test_unknown_user_exits_with_1_and_leaves_recordings_alone(cli):
    leftover = cli / "recorded" / "streamer" / "x_best.ts"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"ts")
    answers(cli, [0, '{"data":[]}', 0])
    assert tsr_module.main(["-u", "streamer"]) == 1
    assert leftover.exists()


def test_unbalanced_quote_in_streamlink_arg_is_a_usage_error(cli, monkeypatch, capsys):
    monkeypatch.setenv("TSR_STREAMLINK_ARG", '--twitch-api-header "Authorization=OAuth abc')
    assert tsr_module.main(["-u", "streamer"]) == 2
    assert "TSR_STREAMLINK_ARG" in capsys.readouterr().out
    assert not (cli / "recorded").exists()


@pytest.mark.parametrize("setting", ["TSR_STREAMLINK", "TSR_FFMPEG", "TSR_TWITCH_CLI"])
def test_missing_binary_exits_with_1(cli, monkeypatch, capsys, setting):
    monkeypatch.setenv(setting, str(cli / "missing"))
    assert tsr_module.main(["-u", "streamer"]) == 1
    assert setting in capsys.readouterr().out


def test_unusable_root_path_exits_with_1(cli, monkeypatch, capsys):
    (cli / "file").write_text("")
    monkeypatch.setenv("TSR_ROOT_PATH", str(cli / "file"))
    assert tsr_module.main(["-u", "streamer"]) == 1
    assert "Traceback" not in capsys.readouterr().out


def test_cli_exit_codes(cli):
    assert tsr_module.main(["--help"]) == 0
    assert tsr_module.main(["--nonsense"]) == 2
    assert tsr_module.main(["-u", "streamer", "-q", "ultra"]) == 2


def test_lock_lives_in_state_dir_and_blocks_second_instance(rec, tmp_path, capsys):
    assert os.path.exists(tmp_path / "state" / "tsr" / "streamer.lock")
    assert not any(name.endswith(".lock") for _, _, files in os.walk(tmp_path / "recorded") for name in files)
    path = record(rec, "x_best.ts")
    assert tsr_module.main(["-u", "streamer"]) == 1
    assert "already being recorded" in capsys.readouterr().out
    assert os.path.exists(path)


def test_part_files_are_removed_at_start(rec):
    for name in [".part.x.mp4", ".part.y.mp3", "done.mp4", "part.mp4", "x.part.mp4", ".partial.mp4"]:
        open(os.path.join(rec.processed_path, name), "w").close()
    rec.remove_part_files()
    assert processed(rec) == [".partial.mp4", "done.mp4", "part.mp4", "x.part.mp4"]


def test_title_ending_in_part_survives_the_next_start(rec):
    name = rec.build_filename("streamer", "Finale.part", "best", NOW)
    rec.fix_video_file(record(rec, name), name, "best")
    assert processed(rec) == [PREFIX + "Finale.part.mp4"]
    rec.remove_part_files()
    assert processed(rec) == [PREFIX + "Finale.part.mp4"]


def test_startup_scan_skips_symlinks_dotfiles_and_folders(rec, tmp_path):
    victim = tmp_path / "victim.ts"
    victim.write_bytes(b"ts")
    os.symlink(victim, os.path.join(rec.recorded_path, "link_best.ts"))
    record(rec, ".hidden_best.ts")
    os.mkdir(os.path.join(rec.recorded_path, "folder"))
    record(rec, "x_best.ts")
    record(rec, "empty_best.ts", b"")
    rec.scan_recorded()
    rec.executor.shutdown(wait=True)
    assert processed(rec) == ["x.mp4"]
    assert sorted(os.listdir(rec.recorded_path)) == [".hidden_best.ts", "folder", "link_best.ts"]
    assert victim.read_bytes() == b"ts"


def test_exception_in_worker_is_logged(rec, monkeypatch, capsys):
    def broken(*args):
        raise RuntimeError("boom")
    monkeypatch.setattr(rec, "fix_video_file", broken)
    rec.queue_postprocessing("a", "b")
    rec.executor.shutdown(wait=True)
    assert "boom" in capsys.readouterr().out
    assert rec.jobs == set()


def test_no_ffmpeg_is_started_once_aborting(rec, tmp_path):
    rec.abort_postprocessing()
    path = record(rec, "x_best.ts")
    rec.fix_video_file(path, "x_best.ts", "best")
    assert stub_calls(tmp_path) == []
    assert os.path.exists(path)


# --- signals, with tsr.py as a real process --------------------------------

TWITCH_ONCE = f"""#!{sys.executable}
import os, sys
served = os.path.join(os.environ["W"], "served")
if "users" in sys.argv:
    print('{{"data":[{{"id":"1"}}]}}')
elif os.environ.get("LIVE") == "yes" and not os.path.exists(served):
    open(served, "w").close()
    print('{{"data":[{{"type":"live","title":"t"}}]}}')
else:
    print('{{"data":[]}}')
"""

# Writes its target, leaves its pid in $W and then hangs if told to.
WORKER = f"""#!{sys.executable}
import os, sys, time
role = os.path.basename(sys.argv[0])
with open(sys.argv[-1], "wb") as f:
    f.write(b"data")
with open(os.path.join(os.environ["W"], f"{{role}}.{{os.getpid()}}"), "w"):
    pass
if os.environ.get(role.upper() + "_HANG") == "yes":
    time.sleep(600)
"""


class Process:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.work = tmp_path / "w"
        self.work.mkdir()
        for name, text in [("twitch", TWITCH_ONCE), ("streamlink", WORKER), ("ffmpeg", WORKER)]:
            (tmp_path / name).write_text(text)
            (tmp_path / name).chmod(0o755)
        self.recorded = tmp_path / "recorded" / "streamer"
        self.processed = tmp_path / "processed" / "streamer"
        self.recorded.mkdir(parents=True)
        self.processed.mkdir(parents=True)
        self.started = []

    def start(self, **env):
        environ = {k: v for k, v in os.environ.items() if not k.startswith("TSR_")}
        environ.update(
            TSR_CONFIG=str(self.tmp_path / "no-config"), TSR_ROOT_PATH=str(self.tmp_path),
            TSR_TWITCH_CLI=str(self.tmp_path / "twitch"), TSR_STREAMLINK=str(self.tmp_path / "streamlink"),
            TSR_FFMPEG=str(self.tmp_path / "ffmpeg"), XDG_STATE_HOME=str(self.tmp_path / "state"),
            W=str(self.work), **env)
        # The script has to flush on its own, see test_output_reaches_a_pipe_...
        environ.pop("PYTHONUNBUFFERED", None)
        process = subprocess.Popen(
            [sys.executable, tsr_module.__file__, "-u", "streamer"], env=environ,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.started.append(process)
        return process

    def pids(self, role):
        return [int(p.name.split(".")[1]) for p in self.work.glob(f"{role}.*")]

    def wait_for(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timed out waiting"
            time.sleep(0.05)

    def leftover(self, name, content=b"ts"):
        (self.recorded / name).write_bytes(content)


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture
def proc(tmp_path):
    process = Process(tmp_path)
    yield process
    for started in process.started:
        if started.poll() is None:
            started.kill()
        started.wait()
    for role in ("streamlink", "ffmpeg", "inhibit"):
        for pid in process.pids(role):
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_sigterm_while_recording_stops_fast_and_keeps_the_raw_file(proc):
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: proc.pids("streamlink"))
    started = time.monotonic()
    tsr.send_signal(signal.SIGTERM)
    assert tsr.wait(timeout=10) == 0
    assert time.monotonic() - started < 5
    assert not alive(proc.pids("streamlink")[0])
    (raw,) = os.listdir(proc.recorded)
    assert raw.endswith("_best.ts")
    assert os.listdir(proc.processed) == []
    assert proc.pids("ffmpeg") == []

    restarted = proc.start()
    # Not just "something in processed": that is already true while ffmpeg
    # is still writing, and a SIGTERM then leaves the raw file in place.
    proc.wait_for(lambda: os.listdir(proc.processed) and not os.listdir(proc.recorded))
    restarted.send_signal(signal.SIGTERM)
    assert restarted.wait(timeout=10) == 0
    assert os.listdir(proc.recorded) == []
    assert os.listdir(proc.processed)[0].endswith(".mp4")


def test_sigint_while_recording_postprocesses_the_recording(proc):
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: proc.pids("streamlink"))
    tsr.send_signal(signal.SIGINT)
    assert tsr.wait(timeout=10) == 0
    assert not alive(proc.pids("streamlink")[0])
    assert os.listdir(proc.recorded) == []
    (result,) = os.listdir(proc.processed)
    assert result.endswith(".mp4") and not result.startswith(".part.")


def test_sigterm_ends_hanging_ffmpeg_jobs(proc):
    for name in ["a_best.ts", "b_best.ts", "c_best.ts"]:
        proc.leftover(name)
    tsr = proc.start(FFMPEG_HANG="yes")
    proc.wait_for(lambda: len(proc.pids("ffmpeg")) == 2)
    started = time.monotonic()
    tsr.send_signal(signal.SIGTERM)
    assert tsr.wait(timeout=10) == 0
    assert time.monotonic() - started < 5
    assert not any(alive(pid) for pid in proc.pids("ffmpeg"))
    assert len(proc.pids("ffmpeg")) == 2
    assert sorted(os.listdir(proc.recorded)) == ["a_best.ts", "b_best.ts", "c_best.ts"]
    assert os.listdir(proc.processed) == []


def test_sigint_waits_for_ffmpeg_and_second_sigint_ends_it(proc):
    for name in ["a_best.ts", "b_best.ts", "c_best.ts"]:
        proc.leftover(name)
    tsr = proc.start(FFMPEG_HANG="yes")
    proc.wait_for(lambda: len(proc.pids("ffmpeg")) == 2)
    tsr.send_signal(signal.SIGINT)
    with pytest.raises(subprocess.TimeoutExpired):
        tsr.wait(timeout=2)
    assert all(alive(pid) for pid in proc.pids("ffmpeg"))
    tsr.send_signal(signal.SIGINT)
    assert tsr.wait(timeout=10) == 0
    assert not any(alive(pid) for pid in proc.pids("ffmpeg"))
    assert len(proc.pids("ffmpeg")) == 2
    assert sorted(os.listdir(proc.recorded)) == ["a_best.ts", "b_best.ts", "c_best.ts"]
    assert os.listdir(proc.processed) == []


def test_orphaned_streamlink_keeps_the_lock(proc):
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: proc.pids("streamlink"))
    tsr.kill()
    tsr.wait()
    (streamlink_pid,) = proc.pids("streamlink")
    assert alive(streamlink_pid)

    second = proc.start()
    assert second.wait(timeout=10) == 1
    assert "already being recorded" in second.stdout.read()
    (raw,) = os.listdir(proc.recorded)
    assert (proc.recorded / raw).read_bytes() == b"data"
    assert os.listdir(proc.processed) == []

    os.kill(streamlink_pid, signal.SIGTERM)
    proc.wait_for(lambda: not alive(streamlink_pid))
    third = proc.start()
    proc.wait_for(lambda: os.listdir(proc.processed) and not os.listdir(proc.recorded))
    third.send_signal(signal.SIGTERM)
    assert third.wait(timeout=10) == 0


def test_second_instance_exits_with_1_and_first_keeps_running(proc):
    first = proc.start()
    proc.wait_for(lambda: (proc.tmp_path / "state" / "tsr" / "streamer.lock").exists())
    second = proc.start()
    assert second.wait(timeout=10) == 1
    assert first.poll() is None
    first.send_signal(signal.SIGTERM)
    assert first.wait(timeout=10) == 0


def test_output_reaches_a_pipe_while_the_process_is_running(proc):
    tsr = proc.start()
    seen = b""
    deadline = time.monotonic() + 20
    while b"currently offline" not in seen:
        remaining = deadline - time.monotonic()
        assert remaining > 0 and select.select([tsr.stdout], [], [], remaining)[0], f"no output in the pipe: {seen!r}"
        seen += os.read(tsr.stdout.fileno(), 4096)
    assert tsr.poll() is None
    assert seen.index(b"Checking for streamer") < seen.index(b"currently offline")
    tsr.send_signal(signal.SIGTERM)
    # The signal follows the message so closely that now and then it lands
    # between Python's signal check and the system call of the wait. With
    # time.sleep() the handler then only ran after one check interval.
    assert tsr.wait(timeout=5) == 0


@pytest.fixture
def wakeup(rec):
    rec.wakeup_read, rec.wakeup_write = os.pipe()
    os.set_blocking(rec.wakeup_read, False)
    yield rec
    os.close(rec.wakeup_read)
    os.close(rec.wakeup_write)


def test_wait_returns_for_a_signal_that_arrived_before_it(wakeup):
    # What the C-level handler leaves behind when the signal comes in
    # before the system call: a byte in the pipe, no Python handler yet.
    os.write(wakeup.wakeup_write, b"\0")
    started = time.monotonic()
    wakeup.wait_for_wakeup(30)
    assert time.monotonic() - started < 5
    assert select.select([wakeup.wakeup_read], [], [], 0)[0] == []


def test_sleep_goes_on_after_a_signal_whose_handler_returns(wakeup):
    os.write(wakeup.wakeup_write, b"\0")
    started = time.monotonic()
    REAL_SLEEP(wakeup, 0.3)
    assert 0.3 <= time.monotonic() - started < 5


def test_sleep_works_without_the_wakeup_pipe(rec):
    started = time.monotonic()
    REAL_SLEEP(rec, 0.2)
    assert 0.2 <= time.monotonic() - started < 5


def test_sleep_is_interrupted_by_a_signal(wakeup):
    def handler(signum, frame):
        raise KeyboardInterrupt
    previous = signal.signal(signal.SIGUSR1, handler)
    os.set_blocking(wakeup.wakeup_write, False)
    old_fd = signal.set_wakeup_fd(wakeup.wakeup_write, warn_on_full_buffer=False)
    timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGUSR1))
    try:
        timer.start()
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            REAL_SLEEP(wakeup, 30)
        assert time.monotonic() - started < 5
    finally:
        timer.cancel()
        signal.set_wakeup_fd(old_fd)
        signal.signal(signal.SIGUSR1, previous)


@pytest.mark.parametrize("signum, fast", [(signal.SIGINT, False), (signal.SIGTERM, True)])
def test_signal_while_streamlink_is_being_started_stops_it(rec, tmp_path, monkeypatch, signum, fast):
    started = []
    popen = subprocess.Popen

    def interrupted_popen(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        rec.handle_signal(signum, None)
        return started[-1]
    monkeypatch.setattr(subprocess, "Popen", interrupted_popen)
    with pytest.raises(KeyboardInterrupt):
        rec.record([sys.executable, "-c", "import time; time.sleep(600)"])
    (process,) = started
    assert process.returncode is not None
    assert rec.interrupted and rec.fast_shutdown is fast
    assert not rec.spawning and not rec.interrupt_pending


def test_signal_is_not_lost_when_streamlink_cannot_be_started(rec, monkeypatch):
    def failing_popen(*args, **kwargs):
        rec.handle_signal(signal.SIGTERM, None)
        raise FileNotFoundError("streamlink")
    monkeypatch.setattr(subprocess, "Popen", failing_popen)
    with pytest.raises(KeyboardInterrupt):
        rec.record(["streamlink"])
    assert rec.fast_shutdown and not rec.spawning and not rec.interrupt_pending


@pytest.mark.parametrize("pidfd", [True, False])
def test_wait_for_exit_returns_the_exit_code(rec, monkeypatch, pidfd):
    if not pidfd:
        def no_pidfd(pid):
            raise OSError("no pidfd")
        monkeypatch.setattr(os, "pidfd_open", no_pidfd, raising=False)
    process = subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(0.3); sys.exit(7)"])
    assert rec.wait_for_exit(process) == 7


def test_postprocessing_messages_come_before_the_ffmpeg_output(proc):
    (proc.tmp_path / "ffmpeg").write_text(WORKER + 'print("ffmpeg output", flush=True)\n')
    proc.leftover("a_best.ts")
    tsr = proc.start()
    proc.wait_for(lambda: os.listdir(proc.processed) and not os.listdir(proc.recorded))
    tsr.send_signal(signal.SIGTERM)
    out = tsr.communicate(timeout=10)[0]
    assert out.index("Processing file: a_best.ts") < out.index("ffmpeg output") < out.index("Video file repaired")


# --- logging --------------------------------------------------------------

class SlowStream:
    # Hands over to another thread inside every write, the way a real
    # stream can between the text and the newline of a print().
    def __init__(self):
        self.pieces = []

    def write(self, text):
        self.pieces.append(text)
        threading.Event().wait(0.0002)

    def flush(self):
        pass


def test_log_lines_from_threads_do_not_mix(monkeypatch):
    stream = SlowStream()
    monkeypatch.setattr(sys, "stdout", stream)
    def worker(number):
        for i in range(40):
            tsr_module.log(f"thread {number} message {i}")
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    monkeypatch.undo()
    lines = "".join(stream.pieces).splitlines()
    assert sorted(lines) == sorted(f"thread {n} message {i}" for n in range(6) for i in range(40))


def test_offline_is_logged_once(rec, tmp_path, capsys):
    answers(tmp_path, OFFLINE)
    for _ in range(20):
        rec.loopcheck()
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert "streamer currently offline" in out
    assert "every 15 seconds" in out
    assert len(rec.sleeps) == 20


def test_only_status_changes_are_logged(rec, tmp_path, capsys):
    answers(tmp_path, OFFLINE, OFFLINE, LIVE, LIVE, OFFLINE, OFFLINE, [1, "", 0], [1, "", 0], OFFLINE, OFFLINE)
    for _ in range(10):
        rec.loopcheck()
        # Two recordings within the same second share a file name.
        concurrent.futures.wait(list(rec.jobs))
    lines = [line for line in capsys.readouterr().out.splitlines()
             if "offline" in line or "online" in line or "reachable" in line or "stream status" in line]
    assert [line.split("trying")[0].split(",")[0] for line in lines] == [
        "streamer currently offline",
        "streamer online. Stream recording starting...",
        "streamer online. Stream recording starting...",
        "streamer currently offline",
        "Could not check the stream status",
        "Could not check the stream status",
        "Twitch API reachable again.",
        "streamer currently offline",
    ]


def test_recovery_from_an_error_straight_into_a_recording(rec, tmp_path, capsys):
    answers(tmp_path, [1, "", 0], LIVE)
    rec.loopcheck()
    rec.loopcheck()
    rec.executor.shutdown(wait=True)
    out = capsys.readouterr().out
    assert out.index("reachable again") < out.index("streamer online")


# --- metadata -------------------------------------------------------------

# Writes data until the file $W exists.
RECORDING = f"""#!{sys.executable}
import os, sys, time
with open(sys.argv[-1], "wb", buffering=0) as f:
    while not os.path.exists(os.environ["W"]):
        f.write(b"data")
        time.sleep(0.02)
"""


def stream(game_id, game_name, title="t"):
    data = {"type": "live", "title": title, "game_id": game_id, "game_name": game_name, "started_at": "2026-12-15T17:06:58Z"}
    return [0, json.dumps({"data": [data]}), 0]


CHAT = stream("509658", "Just Chatting")
GAME = stream("1", "Merry Nightmares")


@pytest.fixture
def meta(rec, tmp_path, monkeypatch):
    (tmp_path / "stub").write_text(RECORDING)
    monkeypatch.setenv("W", str(tmp_path / "stop"))
    rec.meta_interval = 0.2
    return rec


def metadata_files(tmp_path):
    return sorted((tmp_path / "metadata" / "streamer").glob("*"))


def metadata(tmp_path):
    (path,) = metadata_files(tmp_path)
    return json.loads(path.read_text())


def stop_when(tmp_path, condition):
    # Ends the recording from outside, loopcheck() blocks until then.
    def watch():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not condition():
            REAL_TIME_SLEEP(0.02)
        (tmp_path / "stop").touch()
    thread = threading.Thread(target=watch)
    thread.start()
    return thread


REAL_TIME_SLEEP = time.sleep


def answers_left(tmp_path):
    try:
        return len(json.loads((tmp_path / "answers.json").read_text()))
    except ValueError:
        return None


def names(content):
    return [segment["game_name"] for segment in content["segments"]]


def run_recording(meta, tmp_path, *entries, condition=None):
    answers(tmp_path, *entries)
    def all_answered():
        if answers_left(tmp_path) != 1:
            return False
        REAL_TIME_SLEEP(0.8)
        return True
    thread = stop_when(tmp_path, condition or all_answered)
    meta.loopcheck()
    thread.join()
    meta.executor.shutdown(wait=True)


def test_metadata_has_one_segment_per_change(meta, tmp_path):
    run_recording(meta, tmp_path, CHAT, CHAT, GAME, GAME, CHAT)
    content = metadata(tmp_path)
    assert names(content) == ["Just Chatting", "Merry Nightmares", "Just Chatting"]
    assert content["version"] == 1
    assert content["user"] == "streamer"
    assert content["stream_started_at"] == "2026-12-15T17:06:58Z"
    assert content["tolerance_s"] == 0.2
    first, second, third = content["segments"]
    assert (first["offset_s"], first["game_id"], first["title"]) == (0, "509658", "t")
    assert 0.4 <= second["offset_s"] < third["offset_s"] < 10
    assert first["size_bytes"] < second["size_bytes"] < third["size_bytes"]
    start = datetime.datetime.fromisoformat(content["file_started_at"])
    end = datetime.datetime.fromisoformat(content["file_ended_at"])
    assert start.tzinfo is not None
    assert start <= datetime.datetime.fromisoformat(second["at"]) <= end
    # same name as the finished file, nothing next to it
    (path,) = metadata_files(tmp_path)
    assert re.fullmatch(r"streamer - .* - t\.json", path.name)
    assert os.listdir(tmp_path / "recorded" / "streamer") == []


def test_metadata_new_title_is_a_change(meta, tmp_path):
    run_recording(meta, tmp_path, CHAT, stream("509658", "Just Chatting", "neu \u2764"))
    assert [segment["title"] for segment in metadata(tmp_path)["segments"]] == ["t", "neu \u2764"]


def test_metadata_offline_answer_is_no_change(meta, tmp_path):
    run_recording(meta, tmp_path, CHAT, OFFLINE, CHAT, GAME)
    assert names(metadata(tmp_path)) == ["Just Chatting", "Merry Nightmares"]


def test_metadata_api_outage_is_logged_once_and_recording_goes_on(meta, tmp_path, capsys):
    run_recording(meta, tmp_path, CHAT, [1, "boom", 0], [0, "garbage", 0], [0, '{"error":"x"}', 0], GAME)
    out = capsys.readouterr().out
    assert out.count("Could not update the stream metadata") == 1
    assert "boom" in out
    assert "garbage" not in out
    assert out.count("Stream metadata available again.") == 1
    assert "Error during streamlink recording" not in out
    content = metadata(tmp_path)
    assert names(content) == ["Just Chatting", "Merry Nightmares"]
    assert content["file_ended_at"]
    assert meta.failures == 0 and meta.last_status == tsr_module.STATUS_LIVE


def test_metadata_unexpected_error_in_the_query_is_survived(meta, tmp_path, monkeypatch, capsys):
    original = meta.check_user
    calls = []
    def check_user(*args):
        calls.append(args)
        if len(calls) in (2, 3):
            raise RuntimeError("surprise")
        return original(*args)
    monkeypatch.setattr(meta, "check_user", check_user)
    run_recording(meta, tmp_path, CHAT, GAME)
    assert capsys.readouterr().out.count("surprise") == 1
    assert names(metadata(tmp_path)) == ["Just Chatting", "Merry Nightmares"]


def test_metadata_that_cannot_be_written_does_not_stop_the_recording(meta, tmp_path, capsys):
    (tmp_path / "metadata").write_text("in the way")
    run_recording(meta, tmp_path, CHAT, GAME, CHAT)
    out = capsys.readouterr().out
    assert out.count("Could not write the metadata file") == 1
    assert "Error during streamlink recording" not in out
    assert meta.sleeps == [meta.refresh] and meta.failures == 0


def test_metadata_write_is_repeated_after_an_error(meta, tmp_path):
    blocker = tmp_path / "metadata"
    blocker.write_text("in the way")
    def unblock():
        if answers_left(tmp_path) != 1:
            return False
        blocker.unlink()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not metadata_files(tmp_path):
            REAL_TIME_SLEEP(0.02)
        # written while the recording is still running
        seen.extend(metadata_files(tmp_path))
        return True
    seen = []
    run_recording(meta, tmp_path, CHAT, CHAT, CHAT, condition=unblock)
    assert len(seen) == 1
    assert names(metadata(tmp_path)) == ["Just Chatting"]


def test_metadata_failed_write_keeps_the_previous_file(tmp_path, monkeypatch, capsys):
    recording = tmp_path / "x.ts"
    recording.write_bytes(b"data")
    data = {"game_id": "1", "game_name": "a", "title": "t"}
    item = tsr_module.RecordingMetadata(str(tmp_path / "m" / "x.json"), str(recording), "streamer", data, 3600, None)
    item.started = time.monotonic()
    item.add_segment(data, item.position())
    item.write()
    def full(content, f, **kwargs):
        f.write("{")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(tsr_module.json, "dump", full)
    item.finish()
    assert [p.name for p in (tmp_path / "m").iterdir()] == ["x.json"]
    assert len(json.loads((tmp_path / "m" / "x.json").read_text())["segments"]) == 1
    assert "No space left" in capsys.readouterr().out


def test_metadata_late_answer_does_not_touch_the_finished_file(tmp_path):
    recording = tmp_path / "x.ts"
    recording.write_bytes(b"data")
    asked, release = threading.Event(), threading.Event()
    def check(report):
        asked.set()
        release.wait(10)
        return tsr_module.STATUS_LIVE, {"data": [{"game_id": "2", "game_name": "b", "title": "t"}]}
    data = {"game_id": "1", "game_name": "a", "title": "t"}
    item = tsr_module.RecordingMetadata(str(tmp_path / "x.json"), str(recording), "streamer", data, 0.01, check)
    item.start()
    assert asked.wait(5)
    started = time.monotonic()
    item.finish()
    assert time.monotonic() - started < 1
    before = (tmp_path / "x.json").read_text()
    release.set()
    REAL_TIME_SLEEP(0.3)
    assert (tmp_path / "x.json").read_text() == before
    assert names(json.loads(before)) == ["a"]
    assert json.loads(before)["file_ended_at"]


@pytest.mark.parametrize("mode", ["nofile", "empty"])
def test_recording_without_data_leaves_no_metadata(rec, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("STUB_MODE", mode)
    answers(tmp_path, CHAT)
    rec.loopcheck()
    assert metadata_files(tmp_path) == []


def test_metadata_can_be_switched_off(rec, tmp_path):
    rec.metadata = False
    answers(tmp_path, CHAT)
    rec.loopcheck()
    assert not (tmp_path / "metadata").exists()


@pytest.mark.parametrize("value, enabled, message", [
    ("yes", True, ""),
    ("No", False, ""),
    ("off", True, "Invalid TSR_METADATA value 'off'"),
])
def test_metadata_setting(config, capsys, value, enabled, message):
    recorder = config(f"TSR_METADATA={value}\n")
    out = capsys.readouterr().out
    assert recorder.metadata is enabled
    assert message in out and (message or out == "")


@pytest.mark.parametrize("value, interval, message", [
    ("", 15.0, ""),
    ("60", 60.0, ""),
    ("5", 15.0, "TSR_META_INTERVAL is 5, the check interval cannot be lower than 15"),
    ("soon", 15.0, "Invalid TSR_META_INTERVAL value 'soon', falling back to 15"),
])
def test_metadata_interval_is_independent_of_the_refresh(config, capsys, value, interval, message):
    recorder = config(f"TSR_REFRESH=30\nTSR_META_INTERVAL={value}\n")
    out = capsys.readouterr().out
    assert recorder.refresh == 30.0
    assert recorder.meta_interval == interval
    assert message in out and (message or out == "")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_while_recording_completes_the_metadata(proc, signum):
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: proc.pids("streamlink") and metadata_files(proc.tmp_path))
    tsr.send_signal(signum)
    assert tsr.wait(timeout=10) == 0
    content = metadata(proc.tmp_path)
    assert len(content["segments"]) == 1
    assert content["file_ended_at"]


def test_killed_recorder_leaves_valid_metadata(proc):
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: proc.pids("streamlink") and [p for p in metadata_files(proc.tmp_path) if p.suffix == ".json" and not p.name.startswith(".")])
    tsr.kill()
    tsr.wait()
    content = metadata(proc.tmp_path)
    assert len(content["segments"]) == 1
    assert content["file_ended_at"] is None


def test_hanging_metadata_query_does_not_delay_the_shutdown(proc, monkeypatch):
    # 15 seconds is the lowest interval, so the limit is lowered in a copy.
    script = proc.tmp_path / "tsr_fast.py"
    script.write_text(Path(tsr_module.__file__).read_text().replace("MIN_REFRESH = 15", "MIN_REFRESH = 0.2"))
    monkeypatch.setattr(tsr_module, "__file__", str(script))
    (proc.tmp_path / "twitch").write_text(TWITCH_ONCE.replace(
        "else:", 'elif os.path.exists(served):\n    open(os.path.join(os.environ["W"], "hanging"), "w").close()\n'
        "    import time; time.sleep(20)\nelse:"))
    tsr = proc.start(LIVE="yes", STREAMLINK_HANG="yes", TSR_META_INTERVAL="0.2")
    proc.wait_for((proc.work / "hanging").exists)
    started = time.monotonic()
    tsr.send_signal(signal.SIGTERM)
    assert tsr.wait(timeout=10) == 0
    assert time.monotonic() - started < 5
    assert "Fatal" not in tsr.stdout.read()
    assert metadata(proc.tmp_path)["file_ended_at"]


# --- config file ----------------------------------------------------------

@pytest.fixture
def config(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TSR_"):
            monkeypatch.delenv(name)
    path = tmp_path / "config"
    monkeypatch.setenv("TSR_CONFIG", str(path))
    created = []
    def load(text):
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        created.append(tsr_module.TwitchStreamRecorder())
        return created[-1]
    yield load
    for recorder in created:
        recorder.executor.shutdown(wait=True)


@pytest.mark.parametrize("line, expected", [
    ('TSR_ROOT_PATH="/tmp/x/"', "/tmp/x/"),
    ("TSR_ROOT_PATH='/tmp/x/'", "/tmp/x/"),
    ('TSR_ROOT_PATH = "/tmp/with space/" ', "/tmp/with space/"),
    ('export TSR_ROOT_PATH=/tmp/x/', "/tmp/x/"),
    ('export\tTSR_ROOT_PATH="/tmp/x/"', "/tmp/x/"),
    ('TSR_ROOT_PATH=/tmp/x/ # no inline comments', "/tmp/x/ # no inline comments"),
    ('TSR_ROOT_PATH=/tmp/#1/', "/tmp/#1/"),
    ('TSR_ROOT_PATH="/tmp/x/', '"/tmp/x/'),
    ('TSR_ROOT_PATH="', '"'),
    ('TSR_ROOT_PATH=/tmp/a=b/', "/tmp/a=b/"),
    ('TSR_ROOT_PATH=/tmp/ü/', "/tmp/ü/"),
    ('TSR_ROOT_PATH=', "/recording/"),
    ('TSR_ROOT_PATH=""', "/recording/"),
    ('# TSR_ROOT_PATH=/tmp/x/', "/recording/"),
])
def test_config_values(config, line, expected):
    assert config(line + "\n").root_path == expected


def test_config_quotes_around_several_arguments_are_left_to_shlex(config):
    recorder = config('TSR_STREAMLINK_ARG="--twitch-api-header" "Authorization=OAuth abc"\n')
    assert recorder.streamlink_arg == '"--twitch-api-header" "Authorization=OAuth abc"'
    recorder = config('TSR_STREAMLINK_ARG=--twitch-api-header "Authorization=OAuth abc"\n')
    assert recorder.streamlink_arg == '--twitch-api-header "Authorization=OAuth abc"'
    recorder = config("""TSR_STREAMLINK_ARG='--twitch-api-header "Authorization=OAuth abc"'\n""")
    assert recorder.streamlink_arg == '--twitch-api-header "Authorization=OAuth abc"'


def test_config_without_quotes_is_read_as_before(config, capsys):
    recorder = config(
        "# recorder settings\n"
        "\n"
        "TSR_ROOT_PATH=/home/user/nfs/Recorder\n"
        "TSR_STREAMLINK=streamlink\n"
        "TSR_FFMPEG=ffmpeg\n"
        "TSR_STREAMLINK_ARG=--twitch-api-header Client-ID=abc --twitch-low-latency\n"
        "TSR_TWITCH_CLI=/home/linuxbrew/.linuxbrew/bin/twitch\n"
        "TSR_REFRESH=15.0\n")
    assert (recorder.root_path, recorder.streamlink, recorder.ffmpeg_path, recorder.streamlink_arg,
            recorder.twitch_path, recorder.refresh) == (
        "/home/user/nfs/Recorder", "streamlink", "ffmpeg",
        "--twitch-api-header Client-ID=abc --twitch-low-latency", "/home/linuxbrew/.linuxbrew/bin/twitch", 15.0)
    assert capsys.readouterr().out == ""


def test_config_unknown_key_is_reported_with_its_line(config, capsys):
    recorder = config("# comment\nTSR_REFRESH=20\nTSR_ROOTPATH=/x\nexport TSR_FFMPG=/y\nnonsense\n")
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3
    assert "'TSR_ROOTPATH'" in out[0] and "line 3" in out[0]
    assert "'TSR_FFMPG'" in out[1] and "line 4" in out[1]
    assert "line 5" in out[2]
    assert recorder.root_path == "/recording/"
    assert recorder.refresh == 20.0


def test_config_precedence_and_empty_environment(config, monkeypatch):
    assert config("TSR_ROOT_PATH=/from/file/\n").root_path == "/from/file/"
    monkeypatch.setenv("TSR_ROOT_PATH", "")
    assert config("TSR_ROOT_PATH=/from/file/\n").root_path == "/from/file/"
    assert config("").root_path == "/recording/"
    monkeypatch.setenv("TSR_ROOT_PATH", "/from/env/")
    assert config("TSR_ROOT_PATH=/from/file/\n").root_path == "/from/env/"
    monkeypatch.setenv("TSR_ROOT_PATH", '"/quoted/in/env/"')
    assert config("").root_path == '"/quoted/in/env/"'


@pytest.mark.parametrize("value, refresh, message", [
    ("20", 20.0, ""),
    ("15", 15.0, ""),
    ("42.5", 42.5, ""),
    ('"30"', 30.0, ""),
    ("nan", 15.0, "Invalid TSR_REFRESH"),
    ("inf", 15.0, "Invalid TSR_REFRESH"),
    ("-inf", 15.0, "Invalid TSR_REFRESH"),
    ("soon", 15.0, "Invalid TSR_REFRESH"),
    ("5", 15.0, "cannot be lower than 15"),
    ("-1", 15.0, "cannot be lower than 15"),
    ("0", 15.0, "cannot be lower than 15"),
])
def test_config_refresh(config, capsys, value, refresh, message):
    recorder = config(f"export TSR_REFRESH={value}\n")
    assert recorder.refresh == refresh
    assert isinstance(recorder.refresh, float)
    out = capsys.readouterr().out
    assert out.count("\n") == (1 if message else 0)
    assert message in out


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_refresh_from_environment_is_checked_too(config, monkeypatch, capsys, value):
    monkeypatch.setenv("TSR_REFRESH", value)
    assert config("").refresh == 15.0
    assert "Invalid TSR_REFRESH" in capsys.readouterr().out


def test_config_that_is_not_utf8_is_reported_and_not_used(config, capsys):
    recorder = config(b"TSR_REFRESH=20\nTSR_ROOT_PATH=/tmp/\xff\xfe/\n")
    assert recorder.root_path == "/recording/"
    assert recorder.refresh == 15.0
    assert "could not read config file" in capsys.readouterr().out


@pytest.mark.parametrize("value, text", [(15.0, "15"), (20.0, "20"), (42.5, "42.5"), (3600.0, "3600"), (1e6, "1000000")])
def test_format_seconds(value, text):
    assert tsr_module.format_seconds(value) == text


# --- command line ---------------------------------------------------------

def refuse_recorder(monkeypatch):
    def refuse():
        raise AssertionError("no recorder may be created here")
    monkeypatch.setattr(tsr_module, "TwitchStreamRecorder", refuse)


def test_positional_argument_is_a_usage_error(cli, monkeypatch, capsys):
    refuse_recorder(monkeypatch)
    assert tsr_module.main(["streamer"]) == 2
    assert tsr_module.main(["-u", "streamer", "extra"]) == 2
    out = capsys.readouterr().out
    assert "'streamer'" in out and "'extra'" in out and out.count("Usage: tsr.py") == 2
    assert not (cli / "recorded").exists()


def test_missing_username_without_a_terminal_is_a_usage_error(cli, monkeypatch, capsys):
    def no_prompt(prompt):
        raise AssertionError("must not prompt without a terminal")
    monkeypatch.setattr("builtins.input", no_prompt)
    assert not sys.stdin.isatty()
    assert tsr_module.main([]) == 2
    assert "Usage: tsr.py" in capsys.readouterr().out
    assert not (cli / "recorded").exists()


def test_missing_username_without_a_terminal_as_a_process(tmp_path):
    result = subprocess.run(
        [sys.executable, tsr_module.__file__], stdin=subprocess.DEVNULL, capture_output=True, text=True,
        env={**os.environ, "TSR_CONFIG": str(tmp_path / "no-config")})
    assert result.returncode == 2
    assert "Usage: tsr.py" in result.stdout
    assert result.stderr == ""


def test_closed_stdin_is_a_usage_error(cli, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", None)
    assert tsr_module.main([]) == 2
    assert "Usage: tsr.py" in capsys.readouterr().out


class Terminal:
    def isatty(self):
        return True


def test_username_is_asked_for_in_a_terminal(cli, monkeypatch):
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", lambda prompt: "Streamer_2")
    answers(cli, [0, '{"data":[]}', 0])
    assert tsr_module.main([]) == 1
    assert (cli / "recorded" / "streamer_2").is_dir()


@pytest.mark.parametrize("error", [EOFError, KeyboardInterrupt])
def test_aborted_prompt_is_a_usage_error_without_traceback(cli, monkeypatch, error):
    def abort(prompt):
        raise error
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", abort)
    assert tsr_module.main([]) == 2
    assert not (cli / "recorded").exists()


def test_version_matches_the_header_comment(capsys, monkeypatch):
    refuse_recorder(monkeypatch)
    assert tsr_module.main(["--version"]) == 0
    out = capsys.readouterr().out
    with open(tsr_module.__file__, encoding="utf-8") as f:
        (header,) = re.findall(r"^# Version: (\S+)$", f.read(), re.MULTILINE)
    assert out == header + "\n"
    assert tsr_module.__version__ == header


def test_help_reads_no_config_and_creates_no_recorder(tmp_path, monkeypatch, capsys):
    unreadable = tmp_path / "config"
    unreadable.mkdir()
    monkeypatch.setenv("TSR_CONFIG", str(unreadable))
    refuse_recorder(monkeypatch)
    assert tsr_module.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Usage: tsr.py")
    assert "Warning" not in out and "config" not in out
    for word in tsr_module.VALID_QUALITIES + tsr_module.VALID_AUDIO + ["--version"]:
        assert word in out


def test_unreadable_config_is_reported_when_recording(cli, monkeypatch, capsys):
    unreadable = cli / "config"
    unreadable.mkdir()
    monkeypatch.setenv("TSR_CONFIG", str(unreadable))
    answers(cli, [0, '{"data":[]}', 0])
    assert tsr_module.main(["-u", "streamer"]) == 1
    assert "could not read config file" in capsys.readouterr().out


def test_unknown_option_is_named(cli, monkeypatch, capsys):
    refuse_recorder(monkeypatch)
    assert tsr_module.main(["--nonsense"]) == 2
    out = capsys.readouterr().out
    assert "nonsense" in out and "Usage: tsr.py" in out


@pytest.mark.parametrize("argv, expected", [
    ([], ("best", "", True)),
    (["-s", "no", "-a", "mp3", "-q", "high"], ("high", "mp3", False)),
    (["--savefile", "YES", "--audio", "ogg", "--quality", "audio_only"], ("audio_only", "ogg", True)),
    (["-s", "No"], ("best", "", False)),
])
def test_options_reach_the_recorder(cli, monkeypatch, argv, expected):
    seen = []
    monkeypatch.setattr(tsr_module.TwitchStreamRecorder, "run", lambda self: seen.append(self) or 0)
    assert tsr_module.main(["-u", "streamer"] + argv) == 0
    (recorder,) = seen
    recorder.executor.shutdown(wait=True)
    assert recorder.username == "streamer"
    assert (recorder.quality, recorder.audio, recorder.savefile) == expected


@pytest.mark.parametrize("argv", [["-s", "maybe"], ["-a", "flac"], ["-q", "ultra"], ["-u"]])
def test_invalid_option_values_create_no_recorder(cli, monkeypatch, argv):
    refuse_recorder(monkeypatch)
    assert tsr_module.main(["-u", "streamer"] + argv) == 2


# --- shutdown lock --------------------------------------------------------

# Stands in for systemd-inhibit: logs its arguments, leaves its pid in $W
# and runs the command behind the options like the real one.
INHIBIT_STUB = f"""#!{sys.executable}
import json, os, sys
if os.environ.get("INHIBIT_FAIL"):
    sys.stderr.write("Failed to inhibit: Access denied\\n")
    sys.exit(1)
with open(os.path.join(os.environ["W"], "calls-inhibit.log"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.path.join(os.environ["W"], f"inhibit.{{os.getpid()}}"), "w"):
    pass
command = [arg for arg in sys.argv[1:] if not arg.startswith("--w") and not arg.startswith("--mode")]
os.execvp(command[0], command)
"""


def install_inhibit_stub(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemd-inhibit").write_text(INHIBIT_STUB)
    (bindir / "systemd-inhibit").chmod(0o755)
    return f"{bindir}:{os.environ['PATH']}"


def inhibit_calls(work):
    log = work / "calls-inhibit.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def inhibit(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", install_inhibit_stub(tmp_path))
    monkeypatch.setenv("W", str(tmp_path))
    monkeypatch.setattr(rec, "build_filename", lambda *args: "fixed_best.ts")
    return rec


def test_shutdown_lock_is_off_by_default(inhibit, tmp_path, monkeypatch):
    assert inhibit.inhibit_shutdown is False
    assert inhibit.inhibit_command("tail") == []
    inhibit.check_inhibit()
    live(inhibit, monkeypatch, title="t")
    assert inhibit_calls(tmp_path) == []


@pytest.mark.parametrize("value, enabled, message", [
    ("yes", True, ""),
    ("YES", True, ""),
    ("no", False, ""),
    ("true", False, "Invalid TSR_INHIBIT_SHUTDOWN value 'true'"),
])
def test_shutdown_lock_setting(config, capsys, value, enabled, message):
    recorder = config(f"TSR_INHIBIT_SHUTDOWN={value}\n")
    out = capsys.readouterr().out
    assert recorder.inhibit_shutdown is enabled
    assert message in out and (message or out == "")


def test_shutdown_lock_command_names_the_streamer(inhibit):
    inhibit.inhibit_shutdown = True
    assert inhibit.inhibit_command("tail", "--pid=1") == [
        "systemd-inhibit", "--what=shutdown", "--mode=block", "--who=tsr", "--why=Recording streamer", "tail", "--pid=1"]


def test_streamlink_is_called_the_same_way_with_and_without_the_lock(inhibit, monkeypatch):
    started = []
    popen = subprocess.Popen

    def recording_popen(command, **kwargs):
        started.append((command, kwargs))
        return popen(command, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    live(inhibit, monkeypatch, title="t")
    inhibit.executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    inhibit.inhibit_shutdown = True
    live(inhibit, monkeypatch, title="t")
    without, ffmpeg_without, with_lock, lock, ffmpeg_with = started
    assert with_lock == without and ffmpeg_with == ffmpeg_without
    assert with_lock[0][0] == inhibit.streamlink
    assert with_lock[1] == {"pass_fds": (inhibit.lock_file.fileno(),)}
    command = lock[0]
    assert command[:5] == ["systemd-inhibit", "--what=shutdown", "--mode=block", "--who=tsr", "--why=Recording streamer"]
    assert command[5] == "tail" and re.fullmatch(r"--pid=\d+", command[6]) and command[7:] == ["-f", "/dev/null"]


def test_shutdown_lock_ends_with_the_recording(inhibit, monkeypatch):
    inhibit.inhibit_shutdown = True
    started = []
    start_inhibitor = inhibit.start_inhibitor
    monkeypatch.setattr(inhibit, "start_inhibitor", lambda pid: started.append(start_inhibitor(pid)) or started[-1])
    live(inhibit, monkeypatch, title="t")
    (inhibitor,) = started
    assert inhibitor.returncode is not None


def test_shutdown_lock_probe_keeps_a_working_lock(inhibit, tmp_path, capsys):
    inhibit.inhibit_shutdown = True
    inhibit.check_inhibit()
    assert inhibit.inhibit_shutdown is True
    assert capsys.readouterr().out == ""
    assert inhibit_calls(tmp_path)[0][-2:] == ["tail", "--version"]


@pytest.mark.parametrize("problem, reason", [
    ("denied", "Failed to inhibit: Access denied"),
    ("missing", "systemd-inhibit not found"),
])
def test_recording_goes_on_without_a_usable_shutdown_lock(inhibit, tmp_path, monkeypatch, capsys, problem, reason):
    if problem == "denied":
        monkeypatch.setenv("INHIBIT_FAIL", "yes")
    else:
        (tmp_path / "empty").mkdir()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    inhibit.inhibit_shutdown = True
    inhibit.check_inhibit()
    out = capsys.readouterr().out
    assert reason in out and "Recording without it" in out
    assert ("polkit" in out) is (problem == "denied")
    assert inhibit.inhibit_shutdown is False
    live(inhibit, monkeypatch, title="t")
    assert processed(inhibit) == ["fixed.mp4"]
    assert inhibit_calls(tmp_path) == []


def test_lock_that_cannot_be_started_does_not_stop_the_recording(inhibit, tmp_path, monkeypatch, capsys):
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    inhibit.inhibit_shutdown = True
    live(inhibit, monkeypatch, title="t")
    assert "recording without a shutdown lock" in capsys.readouterr().out
    assert processed(inhibit) == ["fixed.mp4"]


@pytest.fixture
def locked(proc):
    path = install_inhibit_stub(proc.tmp_path)
    return lambda **env: proc.start(TSR_INHIBIT_SHUTDOWN="yes", PATH=path, **env)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_while_recording_with_shutdown_lock_leaves_no_process(proc, locked, signum):
    tsr = locked(LIVE="yes", STREAMLINK_HANG="yes")
    # The first one is the probe at the start.
    proc.wait_for(lambda: len(proc.pids("inhibit")) == 2)
    (streamlink_pid,) = proc.pids("streamlink")
    assert alive(streamlink_pid)
    assert len([pid for pid in proc.pids("inhibit") if alive(pid)]) == 1
    assert f"--pid={streamlink_pid}" in inhibit_calls(proc.work)[-1]
    tsr.send_signal(signum)
    assert tsr.wait(timeout=10) == 0
    assert not alive(streamlink_pid)
    assert not any(alive(pid) for pid in proc.pids("inhibit"))


def test_orphaned_streamlink_keeps_file_lock_and_shutdown_lock(proc, locked):
    tsr = locked(LIVE="yes", STREAMLINK_HANG="yes")
    proc.wait_for(lambda: len(proc.pids("inhibit")) == 2)
    (streamlink_pid,) = proc.pids("streamlink")
    inhibitor = [pid for pid in proc.pids("inhibit") if alive(pid)]
    assert len(inhibitor) == 1
    tsr.kill()
    tsr.wait()
    assert alive(streamlink_pid) and alive(inhibitor[0])

    second = locked()
    assert second.wait(timeout=10) == 1
    assert "already being recorded" in second.stdout.read()
    assert alive(streamlink_pid) and alive(inhibitor[0])

    os.kill(streamlink_pid, signal.SIGTERM)
    proc.wait_for(lambda: not alive(streamlink_pid) and not alive(inhibitor[0]))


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
