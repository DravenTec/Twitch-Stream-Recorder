# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

Each `## [x.y.z]` section is what the release workflow publishes as the
release notes for the matching `vx.y.z` tag, so keep the wording aimed at
whoever downloads the script.

## [Unreleased]

Dateinamen, Qualitätsstufen und Nachbearbeitung:

- Lange Stream-Titel schneiden nicht mehr die Endung `_<quality>.ts` ab.
  Gekürzt wird nur noch der Titel, und zwar nach Bytes statt Zeichen: der
  Dateiname bleibt bei höchstens 240 Bytes, auch mit Umlauten oder Kanji
  im Titel. Bisher scheiterte die Nachbearbeitung solcher Aufnahmen bei
  jedem Start erneut.
- Aufnahmen aus älteren Versionen, denen die Endung `.ts` fehlt, werden
  beim Start jetzt nachbearbeitet.
- Die Qualität einer Aufnahme wird nicht mehr aus dem Dateinamen erraten.
  Ein Titel, der auf `_audioonly.ts` endet, macht aus einer Videoaufnahme
  keine Audiodatei mehr.
- `-q high`, `medium`, `low` und `mobile` nehmen wieder auf. Die Grenzen
  lagen knapp unter den Stufen, die Twitch tatsächlich anbietet (`480p30`
  zählte als größer als 480p): `medium` nahm 360p auf, `mobile` gar
  nichts. Bietet ein Kanal keinen Stream bis zur gewählten Stufe an, wird
  die beste verfügbare Qualität aufgenommen statt nichts.
- `-a mp3` und `-a ogg` liefern reine Audiodateien. Bei Videoaufnahmen
  landete in der `.ogg` bisher zusätzlich eine Theora-Videospur.
- Schlägt ffmpeg fehl, bleibt in `processed/` keine leere oder halbe Datei
  mehr liegen: geschrieben wird in eine `.part`-Datei, die erst nach
  Erfolg ihren endgültigen Namen bekommt. Die Aufnahme bleibt in
  `recorded/` und wird beim nächsten Start erneut versucht.
- Leere Aufnahmen (0 Bytes, etwa nach einem Abbruch von streamlink) werden
  gelöscht statt an ffmpeg übergeben.
- `TSR_STREAMLINK_ARG` versteht Anführungszeichen, zum Beispiel
  `--twitch-api-header "Authorization=OAuth abc"`.
- Ein Stream ohne Titel in der API-Antwort wird aufgenommen statt
  fünf Minuten zu warten.
- Der Kommentar zu `--twitch-disable-ads` im Skript stimmte nicht:
  streamlink filtert Werbung erst ab 7.5 von selbst. Mit älteren Versionen
  (Debian 12: 5.2.1, Debian 13: 7.3.0) gehört das Flag in
  `TSR_STREAMLINK_ARG`. Der Default bleibt ohne das Flag, weil neuere
  Versionen davor warnen.
- Tests unter `tests/` (pytest).

## [2.0.0]

Rückkehr zur semantischen Versionierung und erster Release, der
automatisch entsteht.

Zwischen `v.1.2.0` (Juni 2023) und dieser Version liegen 29 Commits, die
zwischenzeitlich unter Datums-Versionen wie `01.02.2026-1130`
veröffentlicht wurden. Was in dieser Zeit dazugekommen ist:

- Konfiguration über `~/.config/tsr/config`, dazu Umgebungsvariablen und
  dokumentierte Kommandozeilenoptionen
- Korrigierte Qualitätserkennung, robustere Fehlerauswertung und
  aufgeräumtes Thread-Handling
- Nachbearbeitung: `ffmpeg -y`, echtes AAC-Remux statt bloßer
  Umbenennung, sauberes Aufräumen der Zwischendateien
- README dokumentiert Optionen, Konfiguration und die Nachbearbeitung

Der Sprung auf 2.0.0 markiert den Bruch im Versionsschema, nicht eine
inkompatible Änderung am Skript selbst — die letzten Tags waren Daten,
und `v1.x` ist auf dem GitHub-Spiegel bereits vergeben.

Ab hier entsteht zu jedem Tag `v*` automatisch ein Release mit `tsr.py`
als Anhang; der Workflow prüft dabei, dass Tag und Versionszeile in
`tsr.py` übereinstimmen.
