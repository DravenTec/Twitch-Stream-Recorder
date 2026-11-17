import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
import time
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
    monkeypatch.setattr(tsr_module.time, "sleep", recorder.sleeps.append)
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
def test_invalid_username_is_a_usage_error(cli, username, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "")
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
    for name in ["x.part.mp4", "y.part.mp3", "done.mp4", "part.mp4"]:
        open(os.path.join(rec.processed_path, name), "w").close()
    rec.remove_part_files()
    assert processed(rec) == ["done.mp4", "part.mp4"]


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
            W=str(self.work), PYTHONUNBUFFERED="1", **env)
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
    for role in ("streamlink", "ffmpeg"):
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
    proc.wait_for(lambda: os.listdir(proc.processed))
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
    assert result.endswith(".mp4") and ".part" not in result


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
