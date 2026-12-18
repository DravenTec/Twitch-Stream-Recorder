# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

Each `## [x.y.z]` section is what the release workflow publishes as the
release notes for the matching `vx.y.z` tag, so keep the wording aimed at
whoever downloads the script.

## [2.2.0]

### Added
- **Metadaten zur Aufnahme:** Während der Aufnahme fragt tsr.py alle 15
  Sekunden Kategorie und Titel ab und schreibt jeden Wechsel mit Zeitpunkt
  nach `<root_path>/metadata/<streamer>/`, eine JSON-Datei pro Aufnahme.
  Das ist ab Werk eingeschaltet, `TSR_METADATA=no` schaltet es ab,
  `TSR_META_INTERVAL` ändert den Abstand unabhängig von `TSR_REFRESH`
  (mindestens 15 Sekunden). Fehler dabei stehen im Log und halten die
  Aufnahme nicht auf. Die Aufnahme selbst ändert sich nicht.
- **README:** Abschnitt zu Aufnahmen, die bei hakelndem Stream in viele kurze
  Dateien zerfallen, mit der passenden streamlink-Option und ihren Nachteilen.

## [2.1.0]

Fehlerbehebungen quer durch Aufnahme, Nachbearbeitung, Signale und
Konfiguration, dazu eine optionale Sperre gegen das Herunterfahren und
eine Anleitung für den Betrieb als systemd-Dienst.

Was sich beim Update ändert:

- **Python 3.11 oder neuer** ist Voraussetzung (bisher 3.8).
- **Exit-Codes:** 0 nur noch nach regulärem Ende, 1 bei Laufzeitfehlern,
  2 bei Aufruffehlern. Bisher war es fast immer 0. Für systemd-Units
  empfohlen ist `Restart=always` mit `RestartPreventExitStatus=2`,
  ein Beispiel steht in der README.
- **Streamername:** nur noch a–z, 0–9 und `_`, höchstens 25 Zeichen.
  Alles andere ist ein Aufruffehler.
- **Eine Instanz pro Streamer:** Eine zweite endet mit Exit-Code 1.
- **Qualitätsstufen:** `high`, `medium`, `low` und `mobile` schließen
  ihre namensgebende Stufe jetzt ein (`medium` nimmt 480p statt 360p auf,
  `mobile` nahm bisher gar nichts auf) und fallen auf die beste
  verfügbare Qualität zurück, wenn der Kanal nichts bis zur gewählten
  Stufe anbietet.
- **Werbung:** `--twitch-disable-ads` ist weiterhin nicht voreingestellt.
  Mit streamlink vor 7.5 (Debian 12 und 13) gehört das Flag in
  `TSR_STREAMLINK_ARG`, sonst wird Werbung mit aufgenommen.
- **Log:** „offline“ steht nur noch bei einem Zustandswechsel im Log, und
  die Meldung bei API-Fehlern heißt jetzt `Could not check the stream
  status, trying again in N seconds.` Skripte, die auf den alten Text
  warten, müssen angepasst werden.
- **Config-Datei:** Unbekannte Schlüssel werden gemeldet, leere Werte
  gelten als nicht gesetzt.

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
  mehr liegen: geschrieben wird in eine versteckte Datei
  `.part.<Dateiname>`, die erst nach Erfolg ihren endgültigen Namen
  bekommt. Die Aufnahme bleibt in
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

Prozesse, Signale und Fehlerpfade:

- Pro Streamer läuft nur noch eine Instanz. Das Lock liegt unter
  `~/.local/state/tsr/<streamer>.lock` (bzw. `$XDG_STATE_HOME/tsr/`) und
  wird von streamlink mitgehalten. Bisher konnte ein Neustart eine Datei
  nachbearbeiten und löschen, in die ein übrig gebliebener streamlink noch
  schrieb; jetzt endet der Start mit einer Meldung, bis dieser streamlink
  fertig ist.
- `systemctl stop` und `kill` (SIGTERM) beenden streamlink und ffmpeg mit,
  statt sie verwaist weiterlaufen zu lassen. Nachbearbeitet wird dabei
  nicht: die Aufnahme bleibt in `recorded/` und wird beim nächsten Start
  verarbeitet.
- Ctrl+C während einer Aufnahme beendet streamlink und bearbeitet die
  Aufnahme noch nach, statt sie liegen zu lassen. Ein zweites Ctrl+C
  bricht die Nachbearbeitung ab; auch dann bleibt die Aufnahme in
  `recorded/`.
- Der Streamername wird geprüft (a–z, 0–9, `_`, höchstens 25 Zeichen) und
  in Kleinbuchstaben umgewandelt. `-u ../../name` griff bisher auf
  Verzeichnisse außerhalb von `TSR_ROOT_PATH` zu.
- Exit-Codes: 0 nach regulärem Ende (Signal, Ctrl+C, `--help`), 1 bei
  Laufzeitfehlern (Streamer existiert nicht, Lock belegt, streamlink,
  ffmpeg oder twitch-cli nicht gefunden, Verzeichnis nicht anlegbar),
  2 bei Aufruffehlern (ungültige Option, ungültiger Streamername,
  unbalancierte Anführungszeichen in `TSR_STREAMLINK_ARG`). Bisher war es
  fast immer 0.
- Ist die Twitch-API beim Start nicht erreichbar, wird der Start
  wiederholt statt das Programm zu beenden. Beendet wird nur noch, wenn die
  API antwortet, dass es den Streamer nicht gibt.
- Ein hängender twitch-cli-Aufruf wird nach 30 Sekunden abgebrochen.
- Liefert twitch-cli eine Fehlermeldung statt eines Ergebnisses (etwa
  `{"error":"Unauthorized","status":401}`), gilt das als Fehler und nicht
  mehr als „offline“.
- Fehlermeldungen von twitch-cli enthalten Exit-Code, stderr und stdout.
  twitch-cli schreibt seine Fehler auf stdout, im Log stand deshalb nur
  eine leere Meldung.
- Nach Fehlern wird 15, 30, 60, 120 und dann jeweils 300 Sekunden gewartet
  statt sofort fünf Minuten; nach dem ersten Erfolg beginnt die Folge von
  vorn. Das gilt auch, wenn streamlink mehrfach hintereinander nichts
  aufnimmt.
- Beim Start werden nur noch reguläre Dateien aus `recorded/`
  nachbearbeitet, keine Symlinks und keine versteckten Dateien, und erst
  nachdem der Streamer geprüft ist. Liegengebliebene `.part.*`-Dateien in
  `processed/` werden entfernt.
- ffmpeg liest nicht mehr von der Konsole mit.
- `kill` und `systemctl stop` wirken sofort. Traf das Signal genau in dem
  Moment ein, in dem das Skript sich schlafen legte, wurde es erst nach
  der Wartezeit bemerkt: nach bis zu 15 Sekunden, nach API-Fehlern bis zu
  fünf Minuten, während einer Aufnahme erst an deren Ende. Dasselbe galt
  für das zweite Ctrl+C während der Nachbearbeitung.
- Ein Signal genau während des Starts von streamlink beendet diesen
  streamlink mit. Bisher konnte er übrig bleiben und den nächsten Start
  blockieren.
- Benötigt Python 3.11 oder neuer.

Log, Konfiguration und Kommandozeile:

- Meldungen erscheinen sofort und in der richtigen Reihenfolge, auch als
  systemd-Dienst oder in einer Pipe ohne `PYTHONUNBUFFERED=1`. Bisher kamen
  sie blockweise und erst nach der Ausgabe von streamlink und ffmpeg an.
- Meldungen aus der Nachbearbeitung und aus der Hauptschleife landen nicht
  mehr gelegentlich in derselben Zeile.
- „offline“ wird nicht mehr bei jeder Prüfung geloggt (5760 Zeilen pro Tag
  und Streamer), sondern nur noch, wenn sich der Zustand ändert: einmal
  beim Start, beim Wechsel zwischen online und offline und wenn die
  Twitch-API nach einem Fehler wieder antwortet. Fehler und der Beginn
  jeder Aufnahme stehen weiterhin jedes Mal im Log.
- Config-Datei: Ein Paar Anführungszeichen um den Wert
  (`TSR_ROOT_PATH="/srv/rec/"`) und ein vorangestelltes `export` werden
  entfernt. Bisher entstand aus den Anführungszeichen ein Verzeichnis
  namens `"`.
- Config-Datei: Unbekannte Schlüssel, etwa ein vertipptes `TSR_ROOTPATH`,
  werden mit Zeilennummer gemeldet statt still ignoriert.
- Leere Werte in Config-Datei oder Umgebung (`TSR_ROOT_PATH=`) gelten als
  nicht gesetzt. Bisher wurde dann relativ zum Arbeitsverzeichnis
  aufgenommen.
- Die Config-Datei wird als UTF-8 gelesen, unabhängig von der Locale.
- Kommentare in der Config-Datei gibt es weiterhin nur als eigene Zeile:
  `#` hinter einem Wert gehört zum Wert, weil es in Pfaden und
  streamlink-Argumenten vorkommen darf.
- `TSR_REFRESH=nan` oder `inf` fällt auf 15 Sekunden zurück, statt die
  Prüfschleife mit Fehlern laufen zu lassen. Werte unter 15 werden schon
  beim Start gemeldet und angehoben.
- Neue Option `--version`.
- Argumente ohne Option (`tsr.py streamer`) werden nicht mehr still
  verworfen, sondern sind ein Aufruffehler (Exit-Code 2) mit Hinweis auf
  `-u`. Unbekannte Optionen werden beim Namen genannt.
- Ohne `-u` wird nur noch in einem Terminal nach dem Streamer gefragt. Als
  Dienst oder mit umgeleiteter Eingabe endet der Aufruf mit der
  Kurzanleitung und Exit-Code 2 statt mit einem Traceback.
- `--help` und Aufruffehler lesen keine Config mehr.

Sperre gegen Herunterfahren (optional):

- Neue Einstellung `TSR_INHIBIT_SHUTDOWN=yes` (Default `no`): Solange eine
  Aufnahme läuft, hält tsr.py eine systemd-Sperre gegen das Herunterfahren.
  `shutdown`, `poweroff` und `reboot` werden dann mit einer Meldung
  abgelehnt, die den Streamer nennt (`Operation inhibited by "tsr" …
  reason is "Recording <streamer>"`). `systemd-inhibit --list` zeigt die
  Sperre, `systemctl poweroff -i` übergeht sie. Nach dem Ende der Aufnahme
  ist sie weg; die Nachbearbeitung hält keine Sperre.
- Die Sperre gilt für jeden Aufruf ohne `-i`, also auch für ein
  Herunterfahren durch den Hypervisor oder eine USV-Software. Deshalb ist
  sie nicht voreingestellt. Root hält sie erst ab systemd 257 auf
  (Debian 13), davor nur andere Benutzer.
- Voraussetzungen: `systemd-inhibit` und GNU `tail`. Ein Dienst-Benutzer
  ohne Login-Sitzung braucht zusätzlich eine polkit-Regel für
  `org.freedesktop.login1.inhibit-block-shutdown`.
- Kann die Sperre nicht genommen werden (kein `systemd-inhibit`, keine
  Berechtigung), steht das beim Start einmal im Log und es wird ohne
  Sperre aufgenommen. Eine fehlende Sperre verhindert nie eine Aufnahme.
- Belegt ist die Sperre auf Debian 13 mit `systemctl reboot --dry-run`
  und `poweroff --dry-run`. Ein tatsächliches Herunterfahren bei aktiver
  Sperre ist nicht getestet.

Dokumentation und Release-Workflows:

- README: Installation für Debian 12/13 (streamlink aus den Paketquellen
  statt `pip3`, twitch-cli als Release-Binary, Homebrew bleibt als
  Alternative), neue Abschnitte zum Betrieb als systemd-Dienst unter einem
  eigenen Benutzer, zu Exit-Codes, Qualitätsstufen, Config-Format und zur
  Sperre gegen Herunterfahren.
- README: Der Cron-Eintrag zur Token-Erneuerung schreibt das Token nicht
  mehr in eine für alle lesbare Logdatei. Wer nach der alten Anleitung
  eine `~/logs/twitch.log` angelegt hat: `chmod 600`.
- README: Ein OAuth-Token gehört in die Config von streamlink, nicht in
  `TSR_STREAMLINK_ARG` – dort steht es für alle lokalen Benutzer in der
  Prozessliste.
- Die Release-Workflows verwenden `actions/checkout` mit festem Commit.
  Der Forgejo-Workflow prüft zusätzlich, dass `tsr.py --version` zum Tag
  passt.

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

Ab hier entsteht auf Forgejo zu jedem Tag `v*` automatisch ein Release
mit `tsr.py` als Anhang; der Workflow prüft dabei, dass Tag und
Versionszeile in `tsr.py` übereinstimmen. Auf dem GitHub-Spiegel wird
`tsr.py` angehängt, sobald dort ein Release veröffentlicht wird.
