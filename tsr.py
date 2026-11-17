# -*- coding: utf-8 -*-

# Twitch Stream Recorder (tsr.py)
#
# Version: 2.0.0
# Developed by: DravenTec

import os
import time
import json
import sys
import subprocess
import datetime
import getopt
import shlex
import fcntl
import re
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

class TwitchStreamRecorder:
    def __init__(self):

        # Global configuration
        # Every setting below can be overridden without editing this file,
        # either with the environment variable named in its comment or with
        # the same key in the config file (default: ~/.config/tsr/config,
        # overridable via TSR_CONFIG). Format: one KEY=VALUE per line,
        # '#' starts a comment. Precedence: environment variable > config
        # file > built-in default.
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

        # TSR_REFRESH - Default: 15.0
        # Minimum value for checking if a streamer is online is 15 seconds,
        # values below that are automatically set to 15 regardless of the entered value.
        try:
            self.refresh = float(self.get_setting("TSR_REFRESH", 15.0))
        except ValueError:
            print(f"Invalid TSR_REFRESH value, falling back to 15 seconds.")
            self.refresh = 15.0

        # For file post-processing
        self.max_filename_bytes = 240
        self.quality_suffixes = ['_audioonly', '_best', '_high', '_medium', '_low', '_mobile']
        self.valid_qualities = ['best', 'high', 'medium', 'low', 'mobile', 'audio_only']

        # Twitch stopped exposing the high/medium/low/mobile stream names
        # years ago; today the names are e.g. 1080p60, 720p60, 480p30 and
        # the fps suffix varies per channel. Instead of hardcoding names,
        # cap the selection with --stream-sorting-excludes and record the
        # best stream below the cap. Streamlink weights a name as
        # resolution + fps (480p30 = 510), so the caps carry the p60 suffix
        # - a plain '>480p' would exclude 480p30 as well.
        self.quality_caps = {'high': '>720p60', 'medium': '>480p60', 'low': '>360p60', 'mobile': '>160p60'}
        self.valid_audio = ['mp3', 'ogg', 'aac']
        self.audio = ""
        self.savefile = "yes"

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

        self.lock_file = None
        self.twitch_timeout = 30
        self.stop_timeout = 15
        # Seconds to wait after consecutive errors (API, streamlink without
        # a recording, unexpected exceptions); reset by the first success.
        self.backoff_steps = [15, 30, 60, 120, 300]
        self.failures = 0

    def load_config(self):
        config = {}
        config_path = os.environ.get("TSR_CONFIG") or os.path.join(
            os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "tsr", "config")
        try:
            with open(config_path) as f:
                for lineno, line in enumerate(f, start=1):
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    if '=' not in line:
                        print(f"Ignoring invalid line {lineno} in config file {config_path}: {line}")
                        continue
                    key, value = line.split('=', 1)
                    config[key.strip()] = value.strip()
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"Warning: could not read config file {config_path}: {e}")
        return config

    def get_setting(self, name, default):
        value = os.environ.get(name)
        if value is None:
            value = self._config.get(name, default)
        return value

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
            print(f"Post-processing job failed: {error!r}")

    def fix_video_file(self, recorded_filename, filename, quality=None):
        try:
            print(f"Processing file: {filename}")
            if os.path.getsize(recorded_filename) == 0:
                os.remove(recorded_filename)
                print(f"Recording {filename} is empty, removed without post-processing.")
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
                print(f"Post-processing of {filename} aborted, the recording stays in the recorded folder.")
            else:
                print(f"Error during video repair/convert, ffmpeg exited with {e.returncode}")
        except Exception as e:
            print(f"Error during file processing: {e}")

    def process_audio_file(self, recorded_filename, cleaned_filename):
        if self.audio in ('mp3', 'ogg'):
            self.audio_convert(recorded_filename, cleaned_filename, self.audio)
            if self.savefile == 'yes':
                self.audio_convert(recorded_filename, cleaned_filename, 'aac')
        else:
            self.audio_convert(recorded_filename, cleaned_filename, 'aac')
        os.remove(recorded_filename)

    def process_video_file(self, recorded_filename, cleaned_filename):
        if self.audio in self.valid_audio:
            self.audio_convert(recorded_filename, cleaned_filename, self.audio)
        if self.savefile == 'yes' or self.audio not in self.valid_audio:
            self.video_check(recorded_filename, cleaned_filename)
        os.remove(recorded_filename)

    def _ffmpeg(self, source, target, *codec_args):
        # ffmpeg derives the container from the extension, so the marker
        # goes in front of it. The final name only ever appears complete.
        stem, ext = os.path.splitext(target)
        part = f"{stem}.part{ext}"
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
        print(f"Video file repaired, converted to {new_filename} and moved to processed folder.")

    def audio_convert(self, recorded_filename, cleaned_filename, audio_format):
        codec_args = {
            'mp3': ['-vn', '-codec:a', 'libmp3lame', '-qscale:a', self.mp3_quality],
            'ogg': ['-vn', '-codec:a', 'libvorbis', '-qscale:a', self.ogg_quality],
            'aac': ['-vn', '-acodec', 'copy'],
        }[audio_format]
        new_filename = self.replace_ts_suffix(cleaned_filename, f".{audio_format}")
        self._ffmpeg(recorded_filename, os.path.join(self.processed_path, new_filename), *codec_args)
        print(f"Audio file converted to {audio_format} as {new_filename} and moved to processed folder.")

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
        # ".part" marker of the post-processing.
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
        raise KeyboardInterrupt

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
            if os.path.splitext(os.path.splitext(f)[0])[1] == '.part' and os.path.isfile(path) and not os.path.islink(path):
                os.remove(path)
                print(f"Removed unfinished file {f} from processed folder.")

    def scan_recorded(self):
        video_list = []
        for f in sorted(os.listdir(self.recorded_path)):
            path = os.path.join(self.recorded_path, f)
            if not f.startswith('.') and os.path.isfile(path) and not os.path.islink(path):
                video_list.append(f)
        if video_list:
            print(f"Fixing previously recorded files.")
        for f in video_list:
            self.queue_postprocessing(os.path.join(self.recorded_path, f), f)

    def prepare(self):
        if not self.username:
            self.username = input(f"Please specify a streamer: ")
        self.username = self.username.lower()
        if not re.fullmatch(r'[a-z0-9_]{1,25}', self.username):
            print(f"Invalid streamer name: {self.username!r}. Allowed are 1 to 25 characters out of a-z, 0-9 and '_'.")
            return EXIT_USAGE_ERROR

        try:
            shlex.split(self.streamlink_arg)
        except ValueError as e:
            print(f"Invalid TSR_STREAMLINK_ARG ({e}): {self.streamlink_arg}")
            return EXIT_USAGE_ERROR

        for setting, binary in (("TSR_STREAMLINK", self.streamlink), ("TSR_FFMPEG", self.ffmpeg_path), ("TSR_TWITCH_CLI", self.twitch_path)):
            if shutil.which(binary) is None:
                print(f"{binary} not found or not executable, check {setting}.")
                return EXIT_RUNTIME_ERROR

        self.recorded_path = os.path.join(self.root_path, "recorded", self.username)
        self.processed_path = os.path.join(self.root_path, "processed", self.username)
        try:
            os.makedirs(self.recorded_path, exist_ok=True)
            os.makedirs(self.processed_path, exist_ok=True)
        except OSError as e:
            print(f"Could not create the recording folders below {self.root_path}: {e}")
            return EXIT_RUNTIME_ERROR

        try:
            locked = self.acquire_lock()
        except OSError as e:
            print(f"Could not create the lock file {self.lock_path}: {e}")
            return EXIT_RUNTIME_ERROR
        if not locked:
            print(f"{self.username} is already being recorded: another instance or an orphaned streamlink holds {self.lock_path}.")
            return EXIT_RUNTIME_ERROR

        try:
            self.remove_part_files()
        except OSError as e:
            print(f"Could not clean up the processed folder: {e}")
            return EXIT_RUNTIME_ERROR

        if(self.refresh < 15):
            print(f"Check interval should not be lower than 15 seconds.")
            self.refresh = 15
            print(f"System set check interval to 15 seconds.")
        return None

    def run(self):
        exit_code = self.prepare()
        if exit_code is not None:
            return exit_code

        # Registered here and not in __init__: only from here on there is
        # something to shut down.
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, self.handle_signal)

        exit_code = EXIT_OK
        try:
            try:
                if self.wait_for_user():
                    try:
                        self.scan_recorded()
                    except OSError as e:
                        print(f"Could not read the recorded folder, leftover recordings are not processed: {e}")
                    print(f"Checking for {self.username} every {self.refresh} seconds. Record with {self.quality} quality.")
                    while True:
                        try:
                            self.loopcheck()
                        except Exception as e:
                            delay = self.next_backoff()
                            print(f"An unexpected error occurred: {e}. Retrying in {delay} seconds.")
                            time.sleep(delay)
                else:
                    print(f"Username not found. Invalid username or typo.")
                    exit_code = EXIT_RUNTIME_ERROR
            except KeyboardInterrupt:
                pass
            # From here on every further signal means: stop waiting.
            self.interrupted = True
            if not self.fast_shutdown:
                if self.jobs:
                    print(f"Waiting for running post-processing jobs to finish, interrupt again to abort them...")
                self.executor.shutdown(wait=True)
        except KeyboardInterrupt:
            pass
        if self.fast_shutdown:
            if self.jobs:
                print(f"Stopping post-processing, unfinished recordings stay in the recorded folder.")
            self.abort_postprocessing()
        print(f"Twitch Stream Recorder... closing.")
        return exit_code

    def twitch_api(self, resource, query):
        command = [self.twitch_path, "api", "get", resource, "-q", query]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, errors="replace", timeout=self.twitch_timeout)
        except subprocess.TimeoutExpired:
            print(f"Twitch API command timed out after {self.twitch_timeout} seconds.")
            return None
        except OSError as e:
            print(f"Error calling Twitch API: {e}")
            return None
        if result.returncode != 0:
            # twitch-cli 1.1.24 reports its errors on stdout and leaves
            # stderr empty.
            print(f"Error executing Twitch API command, exit code {result.returncode}, "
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
                print(f"Unexpected Twitch API response: {self.shorten(text)!r}")
            delay = self.next_backoff()
            print(f"Could not check the username, trying again in {delay} seconds.")
            time.sleep(delay)

    def check_user(self):
        text = self.twitch_api("streams", f"user_login={self.username}")
        if text is None:
            return STATUS_ERROR, None
        status, info = parse_stream_status(text)
        if status == STATUS_ERROR:
            print(f"Unexpected Twitch API response: {self.shorten(text)!r}")
        return status, info

    def record(self, command):
        process = None
        try:
            process = subprocess.Popen(command, pass_fds=(self.lock_file.fileno(),))
            return process.wait()
        except KeyboardInterrupt:
            if process is not None:
                self.stop_process(process)
            raise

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
        if status == STATUS_ERROR:
            delay = self.next_backoff()
            print(f"{datetime.datetime.now().strftime('%Hh%Mm%Ss')} unexpected error. will try again in {delay} seconds.")
            time.sleep(delay)
        elif status == STATUS_OFFLINE:
            self.failures = 0
            print(f"{self.username} currently offline, checking again in {self.refresh} seconds.")
            time.sleep(self.refresh)
        elif status == STATUS_LIVE:
            print(f"{self.username} online. Stream recording starting...")
            filename = self.build_filename(self.username, info['data'][0].get('title') or '', self.quality, datetime.datetime.now())
            recorded_filename = os.path.join(self.recorded_path, filename)

            cap = self.quality_caps.get(self.quality)
            cap_args = ["--stream-sorting-excludes", cap] if cap else []
            # best-unfiltered ignores the cap: a channel without
            # transcodes has nothing below it and is recorded in the
            # best quality it offers instead of not at all.
            stream_selection = "best,best-unfiltered" if cap else self.quality
            streamlink_record = [self.streamlink] + shlex.split(self.streamlink_arg) + cap_args + ["twitch.tv/" + self.username, "--default-stream", stream_selection, "-o", recorded_filename]
            try:
                returncode = self.record(streamlink_record)
            except KeyboardInterrupt:
                if not self.fast_shutdown:
                    self.queue_recording(recorded_filename, filename)
                raise
            if returncode != 0:
                print(f"Error during streamlink recording, streamlink exited with {returncode}")

            if self.queue_recording(recorded_filename, filename):
                self.failures = 0
                # Always pause before the next online check.
                time.sleep(self.refresh)
            else:
                # A streamlink that fails right away (disk full, binary
                # gone) would otherwise hammer the API in a tight loop.
                delay = self.next_backoff()
                print(f"Recording produced no data. Trying again in {delay} seconds.")
                time.sleep(delay)

def main(argv):
    tsr = TwitchStreamRecorder()
    usage_message = f'''Usage: tsr.py -u <username> -q <quality>
    
Options:
  -h, --help        Display this help message and exit.
  -u, --username    Specify the Twitch streamer's username (required).
  -a, --audio       Choose the audio format for conversion (e.g. mp3).
                    Valid options are: {', '.join(tsr.valid_audio)}.
  -s, --savefile    Decide whether to keep or delete the original file after conversion. 
                    Default is 'yes' (keep the original file). 
                    Use 'no' to delete the original file after conversion.
  -q, --quality     Specify the desired stream quality. Valid options are:
                    {', '.join(tsr.valid_qualities)}.
                    If not specified, the default is 'best'.'''

    try:
        opts, args = getopt.getopt(argv, "hu:q:a:s:", ["help", "username=", "quality=", "audio=", "savefile="])
    except getopt.GetoptError:
        print (usage_message)
        return EXIT_USAGE_ERROR
    
    for opt, arg in opts:
        if opt in ('-h', '--help'):
            print(usage_message)
            return EXIT_OK
        elif opt in ("-u", "--username"):
            tsr.username = arg
        elif opt in ("-a", "--audio"):
            if arg not in tsr.valid_audio:
                print(f"Invalid audio option: '{arg}'. Valid options are: {', '.join(tsr.valid_audio)}.")
                print(usage_message)
                return EXIT_USAGE_ERROR
            tsr.audio = arg
        elif opt in ("-q", "--quality"):
            if arg not in tsr.valid_qualities:
                print(f"Invalid quality option: '{arg}'. Valid options are: {', '.join(tsr.valid_qualities)}.")
                print(usage_message)
                return EXIT_USAGE_ERROR
            tsr.quality = arg
        elif opt in ("-s", "--savefile"):
            if arg.lower() not in ['yes', 'no']:
                print(f"Invalid value for savefile: '{arg}'. Use 'yes' or 'no'.")
                print(usage_message)
                return EXIT_USAGE_ERROR
            tsr.savefile = arg.lower()

    return tsr.run()

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
