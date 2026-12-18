# -*- coding: utf-8 -*-

# Twitch Stream Recorder (tsr.py)
#
# Version: 2.2.0
# Developed by: DravenTec

__version__ = "2.2.0"

import os
import time
import json
import math
import sys
import subprocess
import datetime
import getopt
import shlex
import fcntl
import re
import select
import shutil
import signal
import threading
from concurrent.futures import ThreadPoolExecutor

STATUS_LIVE = 0
STATUS_OFFLINE = 1
STATUS_ERROR = 3

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_USAGE_ERROR = 2

# Lowest allowed check interval and longest wait after repeated errors, in
# seconds.
MIN_REFRESH = 15
MAX_BACKOFF = 300

VALID_QUALITIES = ['best', 'high', 'medium', 'low', 'mobile', 'audio_only']
VALID_AUDIO = ['mp3', 'ogg', 'aac']

# Every other key in the config file is reported as a likely typo.
KNOWN_SETTINGS = ('TSR_ROOT_PATH', 'TSR_STREAMLINK', 'TSR_FFMPEG', 'TSR_STREAMLINK_ARG', 'TSR_TWITCH_CLI', 'TSR_REFRESH',
                  'TSR_INHIBIT_SHUTDOWN', 'TSR_METADATA', 'TSR_META_INTERVAL')

# Format of the metadata files. Other tools read them, so every change of
# the format needs a new number.
METADATA_VERSION = 1

# Marks unfinished output: ffmpeg in the processed folder and the metadata
# files. A finished file can never carry it: its name starts with the
# streamer name, and the startup scan skips hidden files.
PART_PREFIX = '.part.'

USAGE = f'''Usage: tsr.py -u <username> [-q <quality>] [-a <format>] [-s yes|no]

Options:
  -h, --help        Display this help message and exit.
      --version     Display the version and exit.
  -u, --username    Specify the Twitch streamer's username (required;
                    asked for when started in a terminal without it).
  -a, --audio       Choose the audio format for conversion (e.g. mp3).
                    Valid options are: {', '.join(VALID_AUDIO)}.
  -s, --savefile    Decide whether to keep or delete the original file after conversion.
                    Default is 'yes' (keep the original file).
                    Use 'no' to delete the original file after conversion.
  -q, --quality     Specify the desired stream quality. Valid options are:
                    {', '.join(VALID_QUALITIES)}.
                    If not specified, the default is 'best'.'''

_log_lock = threading.Lock()

def log(message):
    # print() writes the text and the newline separately. Without the lock
    # a worker thread and the main thread end up in the same line.
    with _log_lock:
        print(message)

def format_seconds(value):
    return str(int(value)) if value == int(value) else str(value)

def parse_api_data(text):
    # twitch-cli can answer with rc=0 and an error object instead of a
    # result, so only a 'data' list counts as an answer. None means "no
    # usable answer", which callers treat as a transient error.
    try:
        info = json.loads(text)
    except ValueError:
        return None
    if not isinstance(info, dict) or 'error' in info or not isinstance(info.get('data'), list):
        return None
    return info

def parse_stream_status(text):
    info = parse_api_data(text)
    if info is None:
        return STATUS_ERROR, None
    data = info['data']
    if data and isinstance(data[0], dict) and data[0].get('type') == 'live':
        return STATUS_LIVE, info
    return STATUS_OFFLINE, info

def parse_user_exists(text):
    info = parse_api_data(text)
    if info is None:
        return None
    data = info['data']
    if not data:
        return False
    return True if isinstance(data[0], dict) and 'id' in data[0] else None

class RecordingMetadata:
    # Writes the category and title changes of one recording to a JSON file.
    # Nothing in here may disturb the recording: errors are only logged, and
    # the main thread never waits for the API call of the polling thread.

    def __init__(self, path, recording, username, stream, interval, check):
        self.path = path
        self.recording = recording
        self.interval = interval
        self.check = check
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.started = None
        self.unwritten = True
        self.api_failed = False
        self.write_failed = False
        self.stream = stream
        self.content = {
            'version': METADATA_VERSION,
            'user': username,
            'stream_started_at': stream.get('started_at'),
            'file_started_at': None,
            'file_ended_at': None,
            'tolerance_s': int(interval) if interval == int(interval) else interval,
            'segments': [],
        }

    def start(self):
        self.started = time.monotonic()
        self.content['file_started_at'] = self.now()
        self.add_segment(self.stream, self.position())
        try:
            # A daemon: an API call that hangs must not delay the exit.
            threading.Thread(target=self.run, daemon=True).start()
        except RuntimeError as e:
            log(f"Could not watch the stream metadata, the recording goes on: {e}")

    def now(self):
        return datetime.datetime.now().astimezone().isoformat(timespec='seconds')

    def recording_size(self):
        try:
            return os.path.getsize(self.recording)
        except OSError:
            return 0

    def position(self):
        return {'offset_s': round(time.monotonic() - self.started, 1), 'size_bytes': self.recording_size(), 'at': self.now()}

    def add_segment(self, stream, position):
        segment = {**position, **{key: stream.get(key) or '' for key in ('game_id', 'game_name', 'title')}}
        segments = self.content['segments']
        if segments and all(segments[-1][key] == segment[key] for key in ('game_id', 'title')):
            return
        segments.append(segment)
        self.unwritten = True

    def run(self):
        with self.lock:
            if not self.closed.is_set():
                self.write()
        while not self.closed.wait(self.interval):
            self.poll()

    def poll(self):
        # Taken before the call, which can take up to its timeout.
        position = self.position()
        messages = []
        try:
            status, info = self.check(messages.append)
        except Exception as e:
            status, info = STATUS_ERROR, None
            messages.append(repr(e))
        # Logging happens under the lock too: after finish() the main thread
        # may be exiting, and a daemon thread must not hold stdout then.
        with self.lock:
            if self.closed.is_set():
                return
            if status == STATUS_ERROR:
                if not self.api_failed:
                    log(f"Could not update the stream metadata, the recording goes on: {' '.join(messages)}")
                self.api_failed = True
            elif self.api_failed:
                log("Stream metadata available again.")
                self.api_failed = False
            # Offline is no change: the API can lag behind the stream.
            if status == STATUS_LIVE:
                self.add_segment(info['data'][0], position)
            if self.unwritten:
                self.write()

    def finish(self):
        with self.lock:
            self.closed.set()
            if self.started is None:
                return
            if self.recording_size() == 0:
                # Nothing was recorded. A streamlink that keeps failing
                # would leave one file per attempt.
                try:
                    os.remove(self.path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log(f"Could not remove the metadata file {self.path}: {e}")
                return
            self.content['file_ended_at'] = self.now()
            self.write()

    def write(self):
        folder, name = os.path.split(self.path)
        part = os.path.join(folder, PART_PREFIX + name)
        try:
            try:
                os.makedirs(folder, exist_ok=True)
                with open(part, 'w', encoding='utf-8') as f:
                    json.dump(self.content, f, indent=2)
                os.replace(part, self.path)
            except BaseException:
                if os.path.lexists(part):
                    os.remove(part)
                raise
        except Exception as e:
            if not self.write_failed:
                log(f"Could not write the metadata file {self.path}, the recording goes on: {e}")
            self.write_failed = True
        else:
            self.unwritten = False
            self.write_failed = False

class TwitchStreamRecorder:
    def __init__(self):

        # Global configuration
        # Every setting below can be overridden without editing this file,
        # either with the environment variable named in its comment or with
        # the same key in the config file (default: ~/.config/tsr/config,
        # overridable via TSR_CONFIG). Format: one KEY=VALUE per line, a
        # line starting with '#' is a comment. A leading "export " and one
        # pair of quotes around the value are dropped. There are no inline
        # comments, '#' may be part of a path or a streamlink argument.
        # Precedence: environment variable > config file > built-in
        # default; an empty value counts as not set.
        self._config = self.load_config()

        # TSR_ROOT_PATH: folder where the recordings should be stored
        # Example: /home/username/recording/
        self.root_path = self.get_setting("TSR_ROOT_PATH", "/recording/")

        # Default settings when the script is executed without arguments
        # Username corresponds to the streamers name, the name must be lowercase
        self.username = ""
        # Standard quality in which, the stream should be recorded
        # Quality Options: audio_only, best, high, medium, low, mobile
        self.quality = "best"

        # Quality Settings for audio convert
        # MP3 Quality: 0 (highest) to 10 (lowest)
        self.mp3_quality = '2'
        # OGG Quality: 0 (lowest) to 10 (highest)
        self.ogg_quality = '5'

        # TSR_STREAMLINK - Default: streamlink
        # If Streamlink is running in a virtual environment, please specify the path to it.
        self.streamlink = self.get_setting("TSR_STREAMLINK", 'streamlink')

        # TSR_FFMPEG - Default: ffmpeg
        # If ffmpeg is not defined globally please specify the appropriate path
        self.ffmpeg_path = self.get_setting("TSR_FFMPEG", 'ffmpeg')

        # TSR_STREAMLINK_ARG
        # Default: --twitch-api-header Client-ID=ue6666qo983tsx6so1t0vnawi233wa
        # Streamlink running arguments
        # (--twitch-disable-hosting is not set: hosting is gone since
        # Streamlink 5.0. --twitch-disable-ads is not set either: Streamlink
        # 7.5 and later always filter ads and warn that the flag is
        # deprecated. Older versions - Debian 12 ships 5.2.1, Debian 13
        # ships 7.3.0 - only filter ads when the flag is given, so add it
        # here when recording with one of those.)
        self.streamlink_arg = self.get_setting("TSR_STREAMLINK_ARG", '--twitch-api-header Client-ID=ue6666qo983tsx6so1t0vnawi233wa')

        # TSR_TWITCH_CLI - Default: /home/linuxbrew/.linuxbrew/bin/twitch
        # If the installation instructions of Twitch-Cli were followed, the path does not need to be adjusted.
        self.twitch_path = self.get_setting("TSR_TWITCH_CLI", '/home/linuxbrew/.linuxbrew/bin/twitch')

        # TSR_REFRESH - Default: 15
        # Minimum value for checking if a streamer is online is 15 seconds,
        # values below that are automatically set to 15 regardless of the entered value.
        self.refresh = self.get_interval("TSR_REFRESH")

        # TSR_INHIBIT_SHUTDOWN - Default: no
        # 'yes' holds a systemd inhibitor lock while a stream is recorded:
        # shutdown, poweroff and reboot are refused with a message naming
        # the streamer until the recording has ended or the command is
        # given with -i. logind refuses every caller without -i, which
        # includes a shutdown requested by the hypervisor or a UPS daemon,
        # so the lock stays off unless asked for.
        # Needs systemd-inhibit and, for a user without a login session,
        # a polkit rule for org.freedesktop.login1.inhibit-block-shutdown.
        setting = self.get_setting("TSR_INHIBIT_SHUTDOWN", "no")
        self.inhibit_shutdown = setting.lower() == "yes"
        if setting.lower() not in ("yes", "no"):
            log(f"Invalid TSR_INHIBIT_SHUTDOWN value {setting!r}, use 'yes' or 'no'. Recording without a shutdown lock.")

        # TSR_METADATA - Default: yes
        # Writes category and title of the stream with the time of every
        # change to <root_path>/metadata/<streamer>/, one JSON file per
        # recording.
        setting = self.get_setting("TSR_METADATA", "yes")
        self.metadata = setting.lower() != "no"
        if setting.lower() not in ("yes", "no"):
            log(f"Invalid TSR_METADATA value {setting!r}, use 'yes' or 'no'. Writing metadata.")

        # TSR_META_INTERVAL - Default: 15
        # Seconds between two checks for a new category or title while
        # recording, independent of TSR_REFRESH. The minimum is 15 as well.
        self.meta_interval = self.get_interval("TSR_META_INTERVAL")

        # For file post-processing
        self.max_filename_bytes = 240
        self.quality_suffixes = ['_audioonly', '_best', '_high', '_medium', '_low', '_mobile']

        # Twitch stopped exposing the high/medium/low/mobile stream names
        # years ago; today the names are e.g. 1080p60, 720p60, 480p30 and
        # the fps suffix varies per channel. Instead of hardcoding names,
        # cap the selection with --stream-sorting-excludes and record the
        # best stream below the cap. Streamlink weights a name as
        # resolution + fps (480p30 = 510), so the caps carry the p60 suffix
        # - a plain '>480p' would exclude 480p30 as well.
        self.quality_caps = {'high': '>720p60', 'medium': '>480p60', 'low': '>360p60', 'mobile': '>160p60'}
        self.audio = ""
        self.savefile = True

        # Limits how many ffmpeg post-processing jobs run at the same time.
        # This pool is used ONLY for post-processing (fix_video_file): the
        # streamlink recording runs in the main thread and must never be
        # scheduled on this executor, so recording can never be delayed by
        # queued post-processing jobs.
        self.executor = ThreadPoolExecutor(max_workers=2)

        # Running ffmpeg processes, so a shutdown can end them. 'aborting'
        # is set under the same lock and keeps a worker from starting the
        # next ffmpeg after the running ones were collected.
        self.ffmpeg_lock = threading.Lock()
        self.ffmpeg_processes = set()
        self.jobs = set()
        self.aborting = False

        # First Ctrl+C: stop recording, finish the post-processing queue.
        # SIGTERM, SIGHUP or a second Ctrl+C: fast shutdown, the raw files
        # stay in recorded/ for the next start.
        self.interrupted = False
        self.fast_shutdown = False
        # While streamlink and the process holding the shutdown lock are
        # being started the handler only takes a note: an interrupt raised
        # inside Popen() would leave a process that nobody stops.
        self.spawning = False
        self.interrupt_pending = False

        self.recorded_path = None
        self.processed_path = None
        self.lock_path = None
        self.lock_file = None
        # Pipe the signal module writes to on every signal, see
        # wait_for_wakeup(). Set up in run() together with the handlers.
        self.wakeup_read = None
        self.wakeup_write = None
        # Result of the last stream check; only a change is logged.
        self.last_status = None
        self.twitch_timeout = 30
        self.inhibit_timeout = 30
        self.stop_timeout = 15
        # Seconds to wait after consecutive errors (API, streamlink without
        # a recording, unexpected exceptions); reset by the first success.
        self.backoff_steps = [15, 30, 60, 120, MAX_BACKOFF]
        self.failures = 0

    def load_config(self):
        config = {}
        config_path = os.environ.get("TSR_CONFIG") or os.path.join(
            os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "tsr", "config")
        try:
            with open(config_path, encoding="utf-8") as f:
                for lineno, line in enumerate(f, start=1):
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    if '=' not in line:
                        log(f"Ignoring invalid line {lineno} in config file {config_path}: {line}")
                        continue
                    key, value = line.split('=', 1)
                    key = re.sub(r'^export\s+', '', key).strip()
                    if key not in KNOWN_SETTINGS:
                        log(f"Ignoring unknown setting {key!r} in line {lineno} of config file {config_path}.")
                        continue
                    config[key] = self.unquote(value.strip())
        except FileNotFoundError:
            pass
        except (OSError, UnicodeDecodeError) as e:
            log(f"Warning: could not read config file {config_path}, none of its settings are used: {e}")
            return {}
        return config

    def unquote(self, value):
        # Only a value that is one quoted string: '"a" "b"' has to reach
        # shlex unchanged.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'") and value[0] not in value[1:-1]:
            return value[1:-1]
        return value

    def get_setting(self, name, default):
        return os.environ.get(name) or self._config.get(name) or default

    def get_interval(self, name):
        setting = self.get_setting(name, MIN_REFRESH)
        try:
            interval = float(setting)
        except ValueError:
            interval = math.nan
        if not math.isfinite(interval):
            log(f"Invalid {name} value {setting!r}, falling back to {MIN_REFRESH} seconds.")
        elif interval < MIN_REFRESH:
            log(f"{name} is {setting}, the check interval cannot be lower than {MIN_REFRESH} seconds. Using {MIN_REFRESH} seconds.")
        else:
            return interval
        return float(MIN_REFRESH)

    def queue_postprocessing(self, recorded_filename, filename, quality=None):
        future = self.executor.submit(self.fix_video_file, recorded_filename, filename, quality)
        self.jobs.add(future)
        future.add_done_callback(self.job_done)

    def job_done(self, future):
        self.jobs.discard(future)
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            log(f"Post-processing job failed: {error!r}")

    def fix_video_file(self, recorded_filename, filename, quality=None):
        try:
            log(f"Processing file: {filename}")
            if os.path.getsize(recorded_filename) == 0:
                os.remove(recorded_filename)
                log(f"Recording {filename} is empty, removed without post-processing.")
                return
            if quality is None:
                # Only the startup scan gets here: a leftover file carries
                # its quality in the name and nowhere else.
                quality, cleaned_filename = self.get_quality_from_filename(filename)
            else:
                cleaned_filename = self.strip_quality_suffix(filename, self.quality_suffix(quality))
            if quality == 'audio_only':
                self.process_audio_file(recorded_filename, cleaned_filename)
            else:
                self.process_video_file(recorded_filename, cleaned_filename)
        except subprocess.CalledProcessError as e:
            if self.aborting:
                log(f"Post-processing of {filename} aborted, the recording stays in the recorded folder.")
            else:
                log(f"Error during video repair/convert, ffmpeg exited with {e.returncode}")
        except Exception as e:
            log(f"Error during file processing: {e}")

    def process_audio_file(self, recorded_filename, cleaned_filename):
        if self.audio in ('mp3', 'ogg'):
            self.audio_convert(recorded_filename, cleaned_filename, self.audio)
            if self.savefile:
                self.audio_convert(recorded_filename, cleaned_filename, 'aac')
        else:
            self.audio_convert(recorded_filename, cleaned_filename, 'aac')
        os.remove(recorded_filename)

    def process_video_file(self, recorded_filename, cleaned_filename):
        if self.audio in VALID_AUDIO:
            self.audio_convert(recorded_filename, cleaned_filename, self.audio)
        if self.savefile or self.audio not in VALID_AUDIO:
            self.video_check(recorded_filename, cleaned_filename)
        os.remove(recorded_filename)

    def _ffmpeg(self, source, target, *codec_args):
        # ffmpeg derives the container from the extension, so the marker
        # goes in front of the name. The final name only ever appears
        # complete.
        part = os.path.join(os.path.dirname(target), PART_PREFIX + os.path.basename(target))
        command = [self.ffmpeg_path, '-y', '-err_detect', 'ignore_err', '-i', source, *codec_args, part]
        try:
            with self.ffmpeg_lock:
                if self.aborting:
                    raise RuntimeError("post-processing aborted by shutdown")
                # Own session: a Ctrl+C in the terminal goes to the whole
                # foreground process group and would end ffmpeg although
                # the first Ctrl+C is meant to let the queue finish.
                # Without a terminal ffmpeg must not read stdin either.
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
                self.ffmpeg_processes.add(process)
            try:
                returncode = process.wait()
            finally:
                with self.ffmpeg_lock:
                    self.ffmpeg_processes.discard(process)
            # An ffmpeg that was told to stop may still exit with 0, its
            # output is incomplete all the same.
            if returncode != 0 or self.aborting:
                raise subprocess.CalledProcessError(returncode, command)
        except BaseException:
            if os.path.lexists(part):
                os.remove(part)
            raise
        os.replace(part, target)

    def stop_process(self, process):
        # terminate() and kill() are no-ops for a process that is already
        # gone, e.g. because systemd signalled the whole control group.
        process.terminate()
        try:
            process.wait(timeout=self.stop_timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise

    def abort_postprocessing(self):
        with self.ffmpeg_lock:
            self.aborting = True
            processes = list(self.ffmpeg_processes)
        self.executor.shutdown(wait=False, cancel_futures=True)
        for process in processes:
            process.terminate()
        deadline = time.monotonic() + self.stop_timeout
        for process in processes:
            try:
                process.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                process.kill()
        self.executor.shutdown(wait=True)

    def video_check(self, recorded_filename, cleaned_filename):
        new_filename = self.replace_ts_suffix(cleaned_filename, ".mp4")
        self._ffmpeg(recorded_filename, os.path.join(self.processed_path, new_filename), '-c', 'copy', '-movflags', 'faststart')
        log(f"Video file repaired, converted to {new_filename} and moved to processed folder.")

    def audio_convert(self, recorded_filename, cleaned_filename, audio_format):
        codec_args = {
            'mp3': ['-vn', '-codec:a', 'libmp3lame', '-qscale:a', self.mp3_quality],
            'ogg': ['-vn', '-codec:a', 'libvorbis', '-qscale:a', self.ogg_quality],
            'aac': ['-vn', '-acodec', 'copy'],
        }[audio_format]
        new_filename = self.replace_ts_suffix(cleaned_filename, f".{audio_format}")
        self._ffmpeg(recorded_filename, os.path.join(self.processed_path, new_filename), *codec_args)
        log(f"Audio file converted to {audio_format} as {new_filename} and moved to processed folder.")

    def replace_ts_suffix(self, filename, new_ext):
        # Only touch the trailing extension - str.replace would also hit a
        # ".ts" inside the stream title. Files from older versions can lack
        # the extension (name cut off mid-suffix), they get the new one
        # appended.
        if filename.endswith(".ts"):
            return filename[:-3] + new_ext
        return filename + new_ext

    def quality_suffix(self, quality):
        return '_audioonly' if quality == 'audio_only' else f'_{quality}'

    def strip_quality_suffix(self, filename, suffix):
        if filename.endswith(suffix + '.ts'):
            return filename[:-len(suffix + '.ts')] + '.ts'
        return filename

    def get_quality_from_filename(self, filename):
        for suffix in self.quality_suffixes:
            if filename.endswith(suffix + '.ts'):
                quality = 'audio_only' if suffix == '_audioonly' else suffix.strip('_')
                return quality, self.strip_quality_suffix(filename, suffix)
        return 'best', filename

    def sanitize_filename(self, name, max_bytes=None):
        safe = "".join(x for x in name if x.isalnum() or x in [" ", "-", "_", "."]).strip()
        safe = " ".join(safe.split())
        if max_bytes is not None:
            safe = safe.encode()[:max(max_bytes, 0)].decode(errors="ignore").rstrip()
        return safe

    def build_filename(self, username, title, quality, now):
        # Only the title is shortened: prefix and quality suffix are added
        # afterwards, so the name always ends in _<quality>.ts. The limit
        # counts UTF-8 bytes (NAME_MAX is 255) and leaves room for the
        # marker of unfinished post-processing output.
        prefix = f"{self.sanitize_filename(username)} - {now.strftime('%Y-%m-%d %Hh%Mm%Ss')} - "
        suffix = f"{self.quality_suffix(quality)}.ts"
        budget = self.max_filename_bytes - len(prefix.encode()) - len(suffix.encode())
        return prefix + self.sanitize_filename(title, budget) + suffix

    def handle_signal(self, signum, frame):
        if self.fast_shutdown:
            return
        if signum != signal.SIGINT or self.interrupted:
            self.fast_shutdown = True
        self.interrupted = True
        if self.spawning:
            self.interrupt_pending = True
            return
        raise KeyboardInterrupt

    def wait_for_wakeup(self, timeout, fds=()):
        # Returns after a signal, when one of fds is readable or after
        # timeout seconds (None: no limit). time.sleep(), Popen.wait() and
        # a thread join cannot be used for the long waits of the main
        # thread: a signal that arrives between Python's last signal check
        # and the blocking system call only sets a flag, and the handler
        # runs when the call is over - after up to MAX_BACKOFF seconds or
        # at the end of the stream. The byte in the pipe is written by the
        # C-level handler, so select() returns in that case as well.
        watched = [*fds] if self.wakeup_read is None else [self.wakeup_read, *fds]
        readable = select.select(watched, [], [], timeout)[0]
        if self.wakeup_read in readable:
            os.read(self.wakeup_read, 4096)

    def sleep(self, seconds):
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            self.wait_for_wakeup(remaining)

    def wait_for_exit(self, process):
        try:
            pidfd = os.pidfd_open(process.pid)
        except (AttributeError, OSError):
            # Not Linux, a kernel before 5.3 or no descriptor left.
            pidfd = None
        try:
            while process.poll() is None:
                if pidfd is None:
                    self.wait_for_wakeup(1)
                else:
                    self.wait_for_wakeup(None, (pidfd,))
        finally:
            if pidfd is not None:
                os.close(pidfd)
        return process.returncode

    def inhibit_command(self, *command):
        # Empty when the lock is switched off. The lock lives as long as
        # the given command runs.
        if not self.inhibit_shutdown:
            return []
        return ['systemd-inhibit', '--what=shutdown', '--mode=block', '--who=tsr',
                f'--why=Recording {self.username}', *command]

    def check_inhibit(self):
        # A missing lock must never keep a stream from being recorded, so
        # every failure here only switches the lock off.
        command = self.inhibit_command('tail', '--version')
        if not command:
            return
        hint = ""
        if shutil.which(command[0]) is None:
            reason = f"{command[0]} not found"
        else:
            hint = " A user without a login session needs a polkit rule for org.freedesktop.login1.inhibit-block-shutdown."
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        text=True, errors="replace", timeout=self.inhibit_timeout)
                reason = None if result.returncode == 0 else self.shorten(result.stderr) or f"exit code {result.returncode}"
            except subprocess.TimeoutExpired:
                reason = f"no answer after {self.inhibit_timeout} seconds"
            except OSError as e:
                reason = str(e)
        if reason is not None:
            self.inhibit_shutdown = False
            log(f"TSR_INHIBIT_SHUTDOWN: could not take a shutdown lock ({reason}). Recording without it.{hint}")

    def start_inhibitor(self, pid):
        # streamlink is not started through systemd-inhibit: that closes
        # all inherited descriptors, streamlink would lose the lock file,
        # and a signal would only reach the wrapper. Instead the lock is
        # held by a process of its own that ends together with streamlink,
        # also when streamlink outlives this script.
        command = self.inhibit_command('tail', f'--pid={pid}', '-f', '/dev/null')
        if not command:
            return None
        try:
            return subprocess.Popen(command, stdin=subprocess.DEVNULL)
        except OSError as e:
            log(f"Could not start {command[0]}, recording without a shutdown lock: {e}")
            return None

    def next_backoff(self):
        delay = self.backoff_steps[min(self.failures, len(self.backoff_steps) - 1)]
        self.failures += 1
        return delay

    def acquire_lock(self):
        # Not in the recording folder: that can be an NFS mount, where
        # flock is mapped to byte-range locks and is not reliably kept by
        # an inherited descriptor. streamlink inherits this descriptor, so
        # an orphaned streamlink keeps the lock until it ends.
        state_path = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "tsr")
        self.lock_path = os.path.join(state_path, f"{self.username}.lock")
        os.makedirs(state_path, exist_ok=True)
        lock_file = open(self.lock_path, "a")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return False
        self.lock_file = lock_file
        return True

    def remove_part_files(self):
        for f in os.listdir(self.processed_path):
            path = os.path.join(self.processed_path, f)
            if f.startswith(PART_PREFIX) and os.path.isfile(path) and not os.path.islink(path):
                os.remove(path)
                log(f"Removed unfinished file {f} from processed folder.")

    def scan_recorded(self):
        video_list = []
        for f in sorted(os.listdir(self.recorded_path)):
            path = os.path.join(self.recorded_path, f)
            if not f.startswith('.') and os.path.isfile(path) and not os.path.islink(path):
                video_list.append(f)
        if video_list:
            log("Fixing previously recorded files.")
        for f in video_list:
            self.queue_postprocessing(os.path.join(self.recorded_path, f), f)

    def prepare(self):
        if not self.username:
            if sys.stdin is None or not sys.stdin.isatty():
                log(USAGE)
                return EXIT_USAGE_ERROR
            try:
                self.username = input("Please specify a streamer: ")
            except (EOFError, KeyboardInterrupt):
                log("")
                return EXIT_USAGE_ERROR
        self.username = self.username.lower()
        if not re.fullmatch(r'[a-z0-9_]{1,25}', self.username):
            log(f"Invalid streamer name: {self.username!r}. Allowed are 1 to 25 characters out of a-z, 0-9 and '_'.")
            return EXIT_USAGE_ERROR

        try:
            shlex.split(self.streamlink_arg)
        except ValueError as e:
            log(f"Invalid TSR_STREAMLINK_ARG ({e}): {self.streamlink_arg}")
            return EXIT_USAGE_ERROR

        for setting, binary in (("TSR_STREAMLINK", self.streamlink), ("TSR_FFMPEG", self.ffmpeg_path), ("TSR_TWITCH_CLI", self.twitch_path)):
            if shutil.which(binary) is None:
                log(f"{binary} not found or not executable, check {setting}.")
                return EXIT_RUNTIME_ERROR

        self.recorded_path = os.path.join(self.root_path, "recorded", self.username)
        self.processed_path = os.path.join(self.root_path, "processed", self.username)
        try:
            os.makedirs(self.recorded_path, exist_ok=True)
            os.makedirs(self.processed_path, exist_ok=True)
        except OSError as e:
            log(f"Could not create the recording folders below {self.root_path}: {e}")
            return EXIT_RUNTIME_ERROR

        try:
            locked = self.acquire_lock()
        except OSError as e:
            log(f"Could not create the lock file {self.lock_path}: {e}")
            return EXIT_RUNTIME_ERROR
        if not locked:
            log(f"{self.username} is already being recorded: another instance or an orphaned streamlink holds {self.lock_path}.")
            return EXIT_RUNTIME_ERROR

        try:
            self.remove_part_files()
        except OSError as e:
            log(f"Could not clean up the processed folder: {e}")
            return EXIT_RUNTIME_ERROR

        self.check_inhibit()
        return None

    def run(self):
        exit_code = self.prepare()
        if exit_code is not None:
            return exit_code

        # Registered here and not in __init__: only from here on there is
        # something to shut down.
        self.wakeup_read, self.wakeup_write = os.pipe()
        os.set_blocking(self.wakeup_read, False)
        os.set_blocking(self.wakeup_write, False)
        signal.set_wakeup_fd(self.wakeup_write, warn_on_full_buffer=False)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, self.handle_signal)

        exit_code = EXIT_OK
        try:
            try:
                if self.wait_for_user():
                    try:
                        self.scan_recorded()
                    except OSError as e:
                        log(f"Could not read the recorded folder, leftover recordings are not processed: {e}")
                    log(f"Checking for {self.username} every {format_seconds(self.refresh)} seconds. Record with {self.quality} quality.")
                    while True:
                        try:
                            self.loopcheck()
                        except Exception as e:
                            delay = self.next_backoff()
                            log(f"An unexpected error occurred: {e}. Retrying in {delay} seconds.")
                            self.sleep(delay)
                else:
                    log("Username not found. Invalid username or typo.")
                    exit_code = EXIT_RUNTIME_ERROR
            except KeyboardInterrupt:
                pass
            # From here on every further signal means: stop waiting.
            self.interrupted = True
            if not self.fast_shutdown:
                if self.jobs:
                    log("Waiting for running post-processing jobs to finish, interrupt again to abort them...")
                while self.jobs:
                    self.wait_for_wakeup(0.5)
                self.executor.shutdown(wait=True)
        except KeyboardInterrupt:
            pass
        if self.fast_shutdown:
            if self.jobs:
                log("Stopping post-processing, unfinished recordings stay in the recorded folder.")
            self.abort_postprocessing()
        signal.set_wakeup_fd(-1)
        os.close(self.wakeup_read)
        os.close(self.wakeup_write)
        self.wakeup_read = self.wakeup_write = None
        log("Twitch Stream Recorder... closing.")
        return exit_code

    def twitch_api(self, resource, query, report=log):
        command = [self.twitch_path, "api", "get", resource, "-q", query]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, errors="replace", timeout=self.twitch_timeout)
        except subprocess.TimeoutExpired:
            report(f"Twitch API command timed out after {self.twitch_timeout} seconds.")
            return None
        except OSError as e:
            report(f"Error calling Twitch API: {e}")
            return None
        if result.returncode != 0:
            # twitch-cli 1.1.24 reports its errors on stdout and leaves
            # stderr empty.
            report(f"Error executing Twitch API command, exit code {result.returncode}, "
                   f"stderr: {self.shorten(result.stderr)!r}, stdout: {self.shorten(result.stdout)!r}")
            return None
        return result.stdout

    def shorten(self, text, limit=300):
        return text.strip()[:limit]

    def wait_for_user(self):
        # True: user exists. False: the API says there is no such user.
        # Everything else is transient and retried without limit.
        while True:
            text = self.twitch_api("users", f"login={self.username}")
            if text is not None:
                exists = parse_user_exists(text)
                if exists is not None:
                    self.failures = 0
                    return exists
                log(f"Unexpected Twitch API response: {self.shorten(text)!r}")
            delay = self.next_backoff()
            log(f"Could not check the username, trying again in {delay} seconds.")
            self.sleep(delay)

    def check_user(self, report=log):
        text = self.twitch_api("streams", f"user_login={self.username}", report)
        if text is None:
            return STATUS_ERROR, None
        status, info = parse_stream_status(text)
        if status == STATUS_ERROR:
            report(f"Unexpected Twitch API response: {self.shorten(text)!r}")
        return status, info

    def recording_metadata(self, recorded_filename, filename, stream):
        # Named like the finished file, not like the raw recording.
        if not self.metadata:
            return None
        name = self.replace_ts_suffix(self.strip_quality_suffix(filename, self.quality_suffix(self.quality)), ".json")
        path = os.path.join(self.root_path, "metadata", self.username, name)
        return RecordingMetadata(path, recorded_filename, self.username, stream, self.meta_interval, self.check_user)

    def record(self, command, metadata=None):
        process = None
        inhibitor = None
        try:
            self.spawning = True
            try:
                process = subprocess.Popen(command, pass_fds=(self.lock_file.fileno(),))
                inhibitor = self.start_inhibitor(process.pid)
            finally:
                self.spawning = False
                if self.interrupt_pending:
                    self.interrupt_pending = False
                    raise KeyboardInterrupt
            if metadata is not None:
                metadata.start()
            return self.wait_for_exit(process)
        except KeyboardInterrupt:
            if process is not None:
                self.stop_process(process)
            raise
        finally:
            try:
                if metadata is not None:
                    metadata.finish()
            finally:
                if inhibitor is not None:
                    self.stop_process(inhibitor)

    def queue_recording(self, recorded_filename, filename):
        # Returns whether the recording has any data. An empty file is
        # queued as well, fix_video_file removes it.
        if not os.path.exists(recorded_filename):
            return False
        has_data = os.path.getsize(recorded_filename) > 0
        self.queue_postprocessing(recorded_filename, filename, self.quality)
        return has_data

    def loopcheck(self):
        status, info = self.check_user()
        # One line per check would be 5760 lines a day and streamer, so
        # only a change of the status is logged. Errors and the start of a
        # recording are events and logged every time.
        previous, self.last_status = self.last_status, status
        if previous == STATUS_ERROR and status != STATUS_ERROR:
            log("Twitch API reachable again.")
        if status == STATUS_ERROR:
            delay = self.next_backoff()
            log(f"Could not check the stream status, trying again in {delay} seconds.")
            self.sleep(delay)
        elif status == STATUS_OFFLINE:
            self.failures = 0
            if previous != STATUS_OFFLINE:
                log(f"{self.username} currently offline, checking again every {format_seconds(self.refresh)} seconds.")
            self.sleep(self.refresh)
        elif status == STATUS_LIVE:
            log(f"{self.username} online. Stream recording starting...")
            filename = self.build_filename(self.username, info['data'][0].get('title') or '', self.quality, datetime.datetime.now())
            recorded_filename = os.path.join(self.recorded_path, filename)

            cap = self.quality_caps.get(self.quality)
            cap_args = ["--stream-sorting-excludes", cap] if cap else []
            # best-unfiltered ignores the cap: a channel without
            # transcodes has nothing below it and is recorded in the
            # best quality it offers instead of not at all.
            stream_selection = "best,best-unfiltered" if cap else self.quality
            streamlink_record = [self.streamlink] + shlex.split(self.streamlink_arg) + cap_args + ["twitch.tv/" + self.username, "--default-stream", stream_selection, "-o", recorded_filename]
            metadata = self.recording_metadata(recorded_filename, filename, info['data'][0])
            try:
                returncode = self.record(streamlink_record, metadata)
            except KeyboardInterrupt:
                if not self.fast_shutdown:
                    self.queue_recording(recorded_filename, filename)
                raise
            if returncode != 0:
                log(f"Error during streamlink recording, streamlink exited with {returncode}")

            if self.queue_recording(recorded_filename, filename):
                self.failures = 0
                # Always pause before the next online check.
                self.sleep(self.refresh)
            else:
                # A streamlink that fails right away (disk full, binary
                # gone) would otherwise hammer the API in a tight loop.
                delay = self.next_backoff()
                log(f"Recording produced no data. Trying again in {delay} seconds.")
                self.sleep(delay)

def main(argv):
    # Without this, output into a pipe or the journal is block-buffered and
    # shows up late, after the output of streamlink and ffmpeg.
    sys.stdout.reconfigure(line_buffering=True)

    try:
        opts, args = getopt.getopt(argv, "hu:q:a:s:", ["help", "version", "username=", "quality=", "audio=", "savefile="])
    except getopt.GetoptError as e:
        log(f"Error: {e}.")
        log(USAGE)
        return EXIT_USAGE_ERROR
    if args:
        log(f"Unexpected argument: '{args[0]}'. The streamer is given with -u.")
        log(USAGE)
        return EXIT_USAGE_ERROR

    username, quality, audio, savefile = "", None, "", True
    for opt, arg in opts:
        if opt in ('-h', '--help'):
            log(USAGE)
            return EXIT_OK
        elif opt == '--version':
            log(__version__)
            return EXIT_OK
        elif opt in ("-u", "--username"):
            username = arg
        elif opt in ("-a", "--audio"):
            if arg not in VALID_AUDIO:
                log(f"Invalid audio option: '{arg}'. Valid options are: {', '.join(VALID_AUDIO)}.")
                log(USAGE)
                return EXIT_USAGE_ERROR
            audio = arg
        elif opt in ("-q", "--quality"):
            if arg not in VALID_QUALITIES:
                log(f"Invalid quality option: '{arg}'. Valid options are: {', '.join(VALID_QUALITIES)}.")
                log(USAGE)
                return EXIT_USAGE_ERROR
            quality = arg
        elif opt in ("-s", "--savefile"):
            if arg.lower() not in ['yes', 'no']:
                log(f"Invalid value for savefile: '{arg}'. Use 'yes' or 'no'.")
                log(USAGE)
                return EXIT_USAGE_ERROR
            savefile = arg.lower() == 'yes'

    # Created only now: --help and usage errors neither read the config
    # nor start the thread pool.
    tsr = TwitchStreamRecorder()
    tsr.username = username
    if quality is not None:
        tsr.quality = quality
    tsr.audio = audio
    tsr.savefile = savefile
    return tsr.run()

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
