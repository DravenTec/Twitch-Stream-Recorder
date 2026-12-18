## Twitch Stream Recorder (tsr.py)
Twitch Stream Recorder is a Python script for recording live streams from Twitch.
The script allows you to record the stream in various quality options, including audio-only,
and convert the audio to different formats.

Features:
- Record Twitch streams in different qualities (best, high, medium, low, mobile, and audio_only).
- Automatic stream checking to start recording when a streamer goes live.
- Post-processing: recordings are repaired and remuxed to MP4 (`-c copy`, `faststart`) after the stream ends; audio-only recordings are remuxed to `.aac`.
- Convert audio to formats like MP3, OGG, and AAC.
- Unfinished recordings from a previous run are picked up and processed automatically at startup.
- Post-processing runs in the background (max. 2 parallel ffmpeg jobs) and never delays or blocks a recording.
- Configurable via config file (`~/.config/tsr/config`) or environment variables — no need to edit the script.
- Runs as a systemd service without root; one instance per streamer, guarded by a lock.
- Writes down when category and title of the stream change during a recording.
- Optional: block a shutdown of the host while a stream is being recorded.

## Requirements
1. Linux with [Python 3.11](https://www.python.org/downloads/) or higher (the test suite runs with 3.11, 3.13 and 3.14)
2. [streamlink](https://streamlink.github.io/) — tested with 5.2.1, 7.3.0 and 8.6.3; older versions are untested
3. [ffmpeg](https://ffmpeg.org/)
4. [twitch-cli](https://github.com/twitchdev/twitch-cli) (1.1.24 at the time of writing)

## How it works
tsr.py checks via the Twitch API whether the streamer is live and starts recording as soon as they are.
It is recommended that the streamer makes a "Starting soon" at the beginning: it takes about 15-45 seconds
before the Twitch API reports the status Live, and tsr.py only checks every 15 seconds (configurable,
15 seconds is the minimum).

Recordings are written as `.ts` files to `<root_path>/recorded/<streamer>/` and moved to
`<root_path>/processed/<streamer>/` after post-processing. While ffmpeg is still writing, the
file in `processed/` is hidden and called `.part.<filename>`; it only gets its final name once
it is complete. If post-processing fails or is interrupted, the `.ts` stays in `recorded/` and
is processed at the next start.

### Metadata
While a stream is being recorded, tsr.py asks the Twitch API every `TSR_META_INTERVAL` seconds for category and
title and writes every change to `<root_path>/metadata/<streamer>/`, one JSON file per recording
with the name of the finished file:

```json
{
  "version": 1,
  "user": "diedoni",
  "stream_started_at": "2026-12-15T17:06:58Z",
  "file_started_at": "2026-12-15T18:07:05+01:00",
  "file_ended_at": "2026-12-15T21:30:12+01:00",
  "tolerance_s": 15,
  "segments": [
    {
      "offset_s": 0.0,
      "size_bytes": 0,
      "at": "2026-12-15T18:07:05+01:00",
      "game_id": "509658",
      "game_name": "Just Chatting",
      "title": "..."
    }
  ]
}
```

- `stream_started_at` comes from Twitch and is the same for all recordings of one stream.
- `offset_s` is the time since streamlink was started, not the exact position in the video: the
  check interval (`tolerance_s`), the delay of the stream and filtered ads come on top.
  `size_bytes` is the size of the `.ts` file at that moment.
- `file_ended_at` is `null` while the recording is running and stays `null` if tsr.py was killed.
- An error (API not reachable, folder not writable) is logged and never stops the recording. A
  recording without any data leaves no metadata file.
- The files are not deleted by tsr.py. `TSR_METADATA=no` switches them off.

To access the Twitch API it is necessary to install and configure the Twitch CLI.

## Usage
```
python3 tsr.py -u <username> [-q <quality>] [-a <audio format>] [-s <yes|no>]
```

| Option | Description |
| ------ | ----------- |
| `-h`, `--help` | Display the help message and exit. |
| `--version` | Display the version and exit. |
| `-u`, `--username` | The Twitch streamer's username (required). 1 to 25 characters out of `a-z`, `0-9` and `_`; upper case is converted to lower case. Started in a terminal without `-u`, tsr.py asks for the name; without a terminal (service, cron, pipe) it prints the usage and exits with code 2. |
| `-q`, `--quality` | Stream quality: `best`, `high`, `medium`, `low`, `mobile`, `audio_only`. Default: `best`. See [Quality levels](#quality-levels). |
| `-a`, `--audio` | Additionally convert the audio track: `mp3`, `ogg` or `aac`. |
| `-s`, `--savefile` | Only has an effect together with `-a`. `yes` (default): keep the regular result (the `.mp4`, or the `.aac` of an audio-only recording) next to the converted audio file. `no`: keep only the converted audio file. |

The recorded `.ts` file is always removed once post-processing has succeeded; `-s` only decides
which files end up in `processed/`:

| Recording | `-a` | `-s yes` | `-s no` |
| --------- | ---- | -------- | ------- |
| Video | – | `.mp4` | `.mp4` |
| Video | `mp3` / `ogg` / `aac` | `.mp4` and the audio file | audio file only |
| `audio_only` | – or `aac` | `.aac` | `.aac` |
| `audio_only` | `mp3` / `ogg` | `.aac` and `.mp3` / `.ogg` | `.mp3` / `.ogg` only |

Examples:
```bash
# Record with best quality
python3 tsr.py -u diedoni

# Record in low quality and additionally extract the audio as MP3
python3 tsr.py -u diedoni -q low -a mp3

# Audio-only recording, converted to OGG, no additional AAC file
python3 tsr.py -u diedoni -q audio_only -a ogg -s no
```

Arguments without an option (`tsr.py diedoni`) and unknown options are rejected with the usage
text and exit code 2.

Optional: (WIP) [tsrcontrol](https://github.com/DravenTec/tsrcontrol) can also be used for administration.

### Quality levels
Twitch no longer exposes the legacy names `high`/`medium`/`low`/`mobile` (streams are called
e.g. `1080p60`, `720p60`, `480p30` today), so these are mapped to the best available stream up to
a limit:

| `-q` | Records |
| ---- | ------- |
| `best` | the best stream the channel offers |
| `high` | the best stream up to 720p (including `720p60`) |
| `medium` | the best stream up to 480p |
| `low` | the best stream up to 360p |
| `mobile` | the best stream up to 160p |
| `audio_only` | the audio stream |

If a channel offers nothing up to the chosen limit — a channel without transcodes only has its
source quality — the best available stream is recorded instead of nothing. `-q medium` on a
channel that only offers `1080p60` therefore records `1080p60`.

### Exit codes
| Code | Meaning |
| ---- | ------- |
| `0` | Regular end: stopped by a signal (`systemctl stop`, `kill`, Ctrl+C), `--help`, `--version`. |
| `1` | Runtime error: the streamer does not exist, the streamer is already being recorded by another instance, streamlink, ffmpeg or twitch-cli not found, recording folder or lock file cannot be created. |
| `2` | Usage error: invalid or unknown option, invalid streamer name, no streamer given without a terminal, unbalanced quotes in `TSR_STREAMLINK_ARG`. |

Errors while tsr.py is running (Twitch API not reachable, streamlink fails) do not end it: it
waits 15, 30, 60, 120 and then 300 seconds between attempts and starts over after the first success.

### Signals and the lock
- Only one instance runs per streamer. The lock file is `~/.local/state/tsr/<streamer>.lock`
  (respecting `XDG_STATE_HOME`). A second instance for the same streamer exits with code 1.
  streamlink holds the lock as well, so a streamlink that outlived tsr.py (e.g. after `kill -9`)
  blocks the next start until it has ended, instead of losing the file it is still writing.
- `SIGTERM` (`systemctl stop`, `kill`) and `SIGHUP` end tsr.py quickly: streamlink and ffmpeg are
  stopped, nothing is post-processed. The recording stays in `recorded/` and is processed at the
  next start.
- Ctrl+C stops the recording and still finishes post-processing. A second Ctrl+C aborts that as
  well; the recording then stays in `recorded/`.

## Configuration
All settings have sensible defaults and can be overridden without editing the script —
either with a config file or with environment variables. The precedence is:

**environment variable > config file > built-in default**

An empty value (`TSR_ROOT_PATH=`) counts as not set.

### Config file
tsr.py looks for `~/.config/tsr/config` (respecting `XDG_CONFIG_HOME`); an alternative
path can be set with the `TSR_CONFIG` environment variable. The format is one
`KEY=VALUE` per line, encoded as UTF-8:

```ini
# ~/.config/tsr/config
TSR_ROOT_PATH=/home/username/recording/
TSR_REFRESH=30
TSR_TWITCH_CLI=/usr/local/bin/twitch
```

- A line starting with `#` is a comment. There are no comments behind a value: a `#` after the
  value is part of the value, because it may occur in paths and streamlink arguments.
- One pair of quotes around the whole value (`TSR_ROOT_PATH="/srv/rec/"`) and a leading `export `
  are removed.
- Unknown keys, e.g. a mistyped `TSR_ROOTPATH`, are reported with their line number and ignored.

### Settings
The same keys can be set as environment variables, which take precedence over
the config file:

| Key | Default | Description |
| --- | ------- | ----------- |
| `TSR_ROOT_PATH` | `/recording/` | Folder where recordings are stored. |
| `TSR_STREAMLINK` | `streamlink` | Path to the streamlink binary (e.g. inside a virtualenv). |
| `TSR_FFMPEG` | `ffmpeg` | Path to the ffmpeg binary. |
| `TSR_STREAMLINK_ARG` | `--twitch-api-header Client-ID=ue6666qo983tsx6so1t0vnawi233wa` | Extra arguments passed to streamlink. Quotes are understood (`--twitch-api-header "Authorization=OAuth abc"`). Setting it replaces the default. |
| `TSR_TWITCH_CLI` | `/home/linuxbrew/.linuxbrew/bin/twitch` | Path to the Twitch CLI binary. |
| `TSR_REFRESH` | `15` | Seconds between two checks whether the streamer is online (minimum 15). |
| `TSR_METADATA` | `yes` | `no` switches the [metadata files](#metadata) off. |
| `TSR_META_INTERVAL` | `15` | Seconds between two checks for a new category or title while recording (minimum 15), independent of `TSR_REFRESH`. |
| `TSR_INHIBIT_SHUTDOWN` | `no` | `yes` blocks a shutdown of the host while a stream is being recorded. Read [Shutdown lock](#shutdown-lock-optional) before switching it on. |
| `TSR_CONFIG` | `~/.config/tsr/config` | Path to the config file (environment variable only). |

Example:
```bash
TSR_ROOT_PATH=/home/username/recording/ python3 tsr.py -u diedoni
```

Alternatively, the defaults can still be changed directly in the configuration block
at the top of `tsr.py`.

### Ads and streamlink before 7.5
streamlink 7.5 and later always filter Twitch ads. Older versions — Debian 12 ships 5.2.1,
Debian 13 ships 7.3.0 — only filter them with `--twitch-disable-ads`. The flag is not part of the
default because newer versions warn that it is deprecated. With streamlink older than 7.5 add it
yourself:

```ini
TSR_STREAMLINK_ARG=--twitch-api-header Client-ID=ue6666qo983tsx6so1t0vnawi233wa --twitch-disable-ads
```

### Recordings split into many short files
If a stream stalls, streamlink ends the recording as soon as no new segment has arrived for three
times the segment length announced by Twitch (seen: 18 seconds). tsr.py then starts the next
recording, so a shaky stream ends up as a series of short files. The log shows
`No new segments for more than 18.00s. Stopping...`. A higher factor makes streamlink wait longer,
`10` means 60 seconds:

```ini
TSR_STREAMLINK_ARG=--twitch-api-header Client-ID=ue6666qo983tsx6so1t0vnawi233wa --stream-segmented-queue-deadline 10
```

The name of the option depends on the version of streamlink:

| streamlink | Option |
| ---------- | ------ |
| 8.1.1 and later | `--stream-segmented-queue-deadline` |
| 6.1.0 to 8.1.0 (Debian 13: 7.3.0) | `--hls-segment-queue-threshold` |
| before 6.1.0 (Debian 12: 5.2.1) | not available |

streamlink exits on an option it does not know, and nothing is recorded at all. Check with
`streamlink --help` first. Restart the recorder after changing the config file.

Drawbacks:

- If Twitch does not announce the end of a stream, the recording ends up to a minute after it
  instead of 18 seconds. Post-processing and the next online check start that much later, and the
  beginning of a stream that is restarted in the meantime can be missing.
- Missing parts stay missing. They are now a jump inside one file instead of a gap between two, and
  `offset_s` in the [metadata](#metadata) drifts further from the position in the video.
- Values above `10` need a higher `--stream-timeout` as well: it ends the recording after 60 seconds
  without data by default.

### OAuth token
Everything in `TSR_STREAMLINK_ARG` ends up on the command line of streamlink and is visible to
every local user in the process list. Do not put an OAuth token there; use the config file of
streamlink instead and make it readable for its owner only:

```bash
mkdir -p ~/.config/streamlink
echo 'twitch-api-header=Authorization=OAuth YOUR_TOKEN' > ~/.config/streamlink/config
chmod 600 ~/.config/streamlink/config
```

## Install Streamlink and Twitch CLI to run tsr.py
Tested under Debian 13 (Trixie) with Python 3.13.
Debian 12 (Bookworm) has not been re-tested with this version.

1) Install dependencies: `sudo apt install streamlink ffmpeg curl`
   - Debian 12 ships streamlink 5.2.1. A newer one (7.3.0) is available from bookworm-backports:
     `sudo apt install -t bookworm-backports streamlink`
   - `sudo pip3 install streamlink` no longer works on Debian 12 and 13 (PEP 668). If you need a
     newer streamlink than your distribution offers, install it into a virtualenv and point
     `TSR_STREAMLINK` to it.
2) Install Twitch CLI. Either the release binary from
   [GitHub](https://github.com/twitchdev/twitch-cli/releases) (`Linux_x86_64` or `Linux_arm64`):
   ```bash
   curl -fsSLO https://github.com/twitchdev/twitch-cli/releases/download/v1.1.24/twitch-cli_1.1.24_Linux_x86_64.tar.gz
   tar -xzf twitch-cli_1.1.24_Linux_x86_64.tar.gz
   sudo install -m 755 twitch-cli_1.1.24_Linux_x86_64/twitch /usr/local/bin/twitch
   ```
   and set `TSR_TWITCH_CLI=/usr/local/bin/twitch` (step 5), or with Homebrew, which matches the
   default path of `TSR_TWITCH_CLI`:
   - `/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"`
   - `echo 'eval "$(/home/linuxbrew/.linuxbrew/bin/brew shellenv)"' >> /home/$USER/.profile`
     and
     `eval "$(/home/linuxbrew/.linuxbrew/bin/brew shellenv)"`
   - `brew install twitchdev/twitch/twitch-cli`
3) With the following command we now configure the Twitch CLI: `twitch configure`
	- You have to create a Twitch App at https://dev.twitch.tv/ to get Client ID and Secret
	- Set OAuth URL to http://localhost:3000 and use Application Integration as category
4) After `twitch configure` run `twitch token` once
5) Download tsr.py:
   `curl -fsSLO https://github.com/DravenTec/Twitch-Stream-Recorder/releases/latest/download/tsr.py`
   and set your recording folder and the path of the Twitch CLI, either in the config file
   (`TSR_ROOT_PATH=/your/recorder/folder/` and `TSR_TWITCH_CLI=/usr/local/bin/twitch` in
   `~/.config/tsr/config`), via the environment variables of the same name, or by editing
   `tsr.py`
6) Run with `python3 tsr.py -u STREAMERNAME`

Steps 3 and 4 have to be done as the user that runs tsr.py: twitch-cli keeps Client ID, Secret
and token in `~/.config/twitch-cli/.twitch-cli.env`.

## Running as a systemd service
tsr.py does not need root anywhere, so the service runs as a dedicated system user `tsr`. Its
home `/var/lib/tsr` holds the configuration, the credentials of twitch-cli and the lock files;
recordings go to `/srv/tsr` in this example. Steps 1 and 2 of the installation above are
required; the Twitch CLI is expected in `/usr/local/bin/twitch`.

1) Create the user and the recording folder:
   ```bash
   sudo useradd --system --create-home --home-dir /var/lib/tsr --shell /usr/sbin/nologin tsr
   sudo install -d -o tsr -g tsr -m 750 /srv/tsr
   ```
2) Install the script:
   ```bash
   sudo curl -fsSLo /usr/local/bin/tsr.py https://github.com/DravenTec/Twitch-Stream-Recorder/releases/latest/download/tsr.py
   ```
3) Create the config file `/var/lib/tsr/.config/tsr/config`:
   ```bash
   sudo -u tsr mkdir -p /var/lib/tsr/.config/tsr
   sudo -u tsr tee /var/lib/tsr/.config/tsr/config > /dev/null <<'EOF'
   TSR_ROOT_PATH=/srv/tsr/
   TSR_TWITCH_CLI=/usr/local/bin/twitch
   EOF
   ```
   With streamlink older than 7.5 also add the `TSR_STREAMLINK_ARG` line from
   [Ads and streamlink before 7.5](#ads-and-streamlink-before-75).
4) Configure the Twitch CLI as this user (Client ID and Secret as in step 3 of the installation):
   ```bash
   sudo -u tsr twitch configure
   sudo -u tsr twitch token
   ```
5) Create the unit `/etc/systemd/system/tsr@.service`:
   ```ini
   [Unit]
   Description=Twitch Stream Recorder (%i)
   Wants=network-online.target
   After=network-online.target
   # Recording to a network share: wait for the mount
   # RequiresMountsFor=/srv/tsr

   [Service]
   User=tsr
   ExecStart=/usr/bin/python3 /usr/local/bin/tsr.py -u %i
   Restart=always
   RestartSec=30
   RestartPreventExitStatus=2
   StateDirectory=tsr
   StateDirectoryMode=0700
   ReadWritePaths=/srv/tsr
   ProtectSystem=strict
   NoNewPrivileges=yes
   UMask=0027

   [Install]
   WantedBy=multi-user.target
   ```
6) Start one instance per streamer and have it started at boot:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now tsr@diedoni
   ```
7) Look at the log:
   ```bash
   journalctl -u tsr@diedoni -f
   ```
   "offline" is only logged when the state changes, not on every check.

Notes on the unit:
- The part after `@` is the streamer. tsr.py only accepts `a-z`, `0-9` and `_` there, so an
  instance name with a path in it ends with exit code 2 instead of touching other folders.
- `Restart=always`: tsr.py only ends with exit code 0 after a signal, so a recorder that was
  stopped with `kill` comes back after 30 seconds instead of staying down unnoticed. To stop it
  for good use `systemctl stop`.
- `RestartPreventExitStatus=2`: a usage error (invalid streamer name, broken
  `TSR_STREAMLINK_ARG`) will not get better by restarting, the unit stays failed. Exit code 1 is
  retried every 30 seconds — this includes a streamer that does not exist.
- `ProtectSystem=strict` makes the file system read-only for the service. Writable are only
  `/var/lib/tsr` (`StateDirectory=`) and the recording folder (`ReadWritePaths=`, it has to
  exist). If you change `TSR_ROOT_PATH`, change `ReadWritePaths=` and `RequiresMountsFor=` too.
- `StateDirectoryMode=0700` keeps the home of the user closed: twitch-cli stores Client Secret
  and token there in a file that is readable for everyone.
- `KillMode` stays at its default `control-group`, so `systemctl stop` reaches streamlink and
  ffmpeg as well. `PYTHONUNBUFFERED` is not needed, the log is written line by line.
- With `UMask=0027` recordings are readable for the group `tsr`, not for everyone.

What happens on `systemctl stop` and when the host shuts down: the running recording ends, the
`.ts` file stays in `recorded/` and is post-processed when the service starts again. What is lost
is the time the service is not running.

## Shutdown lock (optional)
With `TSR_INHIBIT_SHUTDOWN=yes` tsr.py holds a systemd inhibitor lock while streamlink is
recording. `shutdown`, `poweroff` and `reboot` are then refused with a message that names the
streamer:

```
Operation inhibited by "tsr" (PID 1234 "systemd-inhibit", user tsr), reason is "Recording diedoni".
```

`systemd-inhibit --list` shows the lock, `systemctl reboot -i` (or `poweroff -i`) overrides it.
The lock is gone as soon as the recording has ended; post-processing does not hold one. It is
switched off by default and switched on in the config file:

```ini
TSR_INHIBIT_SHUTDOWN=yes
```

**Read this before switching it on.** The lock does not only stop an admin at the terminal.
logind refuses every shutdown request that does not come with `-i` — according to the systemd
sources this includes `ssh host reboot`, a shutdown requested by the hypervisor and a shutdown
by a UPS daemon. A host that is expected to go down on its own (UPS on battery, hypervisor
maintenance) will then stay up for as long as the stream runs, or be powered off hard. Make
sure every automatic shutdown on that host uses `systemctl poweroff -i` before you enable the
lock. Two places that may need it, both untested here: the kernel setting
`kernel.poweroff_cmd` (default `/sbin/poweroff`, e.g. `sysctl kernel.poweroff_cmd="/usr/bin/systemctl poweroff -i"`)
and `PowerKeyIgnoreInhibited=yes` in `/etc/systemd/logind.conf` for a shutdown that arrives as a
power button event.

State of testing: on Debian 13 (systemd 257) the lock was taken and released as described and
`systemctl reboot --dry-run` / `systemctl poweroff --dry-run` in a terminal were refused. A real
shutdown and requests without a terminal have **not** been tested. Try it on your host before you
rely on it — in either direction.

Requirements:
- `systemd-inhibit`, logind and GNU `tail` (the lock is held by `systemd-inhibit … tail --pid=<streamlink>`).
- systemd 257 or newer (Debian 13) to stop root. With older versions (Debian 12: systemd 252)
  the lock only stops other users; root shuts down regardless.
- root and users with a login session may take the lock without further setup. A service user
  without a session — the `tsr` user from above — needs polkit (`sudo apt install polkitd`) and a
  rule in `/etc/polkit-1/rules.d/50-tsr-inhibit.rules`:
  ```js
  polkit.addRule(function(action, subject) {
      if (action.id == "org.freedesktop.login1.inhibit-block-shutdown" && subject.user == "tsr") {
          return polkit.Result.YES;
      }
  });
  ```

If the lock cannot be taken (no `systemd-inhibit`, no permission), tsr.py says so once at startup
(`TSR_INHIBIT_SHUTDOWN: could not take a shutdown lock (…). Recording without it.`) and records
without it. A missing lock never prevents a recording.

## Automatic token renewal
To ensure that the Twitch token is always renewed, I use crontab and have the token updated once a week.
If you want to update it manually you can do that at any time with `twitch token`.

Set up a cronjob under the user running tsr.py and twitch with `crontab -e`
(for the service user from above: `sudo crontab -u tsr -e`).
In my case, I have the token renewed every Monday at 2am.
`0 2 * * MON /usr/local/bin/twitch token > /dev/null 2>&1`
With Homebrew the path is `/home/linuxbrew/.linuxbrew/bin/twitch`.

The output of `twitch token` contains the token itself, so it is discarded here. If you want a
log to have a clue in case of problems, make sure that nobody else can read it:
`0 2 * * MON umask 077; /usr/local/bin/twitch token > "$HOME/twitch-token.log" 2>&1`

An existing log file keeps its permissions; fix one that was created earlier with
`chmod 600`.
