[English](../en/CONFIGURATION.md) | Deutsch

# Konfiguration

Bearbeite `$INSTALL/config/config.toml` und `$INSTALL/config/.env` mit dem Installationskonto. Belasse beide Dateien auf `0600` und halte sie aus Git, Protokollen und Supportanfragen heraus. Die [TOML-Vorlage](../../config/config.example.toml) beginnt mit einem **aktivierten Beispiel**. Ersetze oder deaktiviere es vor der ersten Abfrage. In der [Vorlage für Zugangsdaten](../../config/.env.example) findest du die Schlüssel für die einzelnen Konten.

## Zugangsdaten

Schreibe in `config/.env` je Zeile ein `KEY=value` in UTF-8. Alles nach dem ersten `=` gehört wörtlich zum Wert. Kommentare stehen in eigenen Zeilen. Verwende weder `export` noch Anführungszeichen, Variablenersetzung oder Shell-Ausdrücke. Lade die Datei nie mit `source` und veröffentliche sie nicht. Die Datei muss dem ausführenden Konto gehören, regulär und höchstens 64 KiB groß sein. Zulässig sind `0600` und schreibgeschützt `0400`. Symbolische Links, fehlerhafte Zeilen und doppelte Schlüssel werden abgelehnt.

| Schlüssel in `config/.env` | Verwendung |
| --- | --- |
| `UCON_ACCOUNT`, `UCON_PASSWORD` | Ucon-Geräteliste, aktive Ucon-Kameras und historische Ucon-Aufnahmen |
| `UBOX_ACCOUNT`, `UBOX_PASSWORD` | UBox-Geräteliste und aktive UBox-Kameras |
| `SMTP_PASSWORD`, `SMTP_PORTAL_PASSWORD` oder ein anderer in `password_env` angegebener Schlüssel | Anmeldung für die jeweilige SMTP-Route |
| `ALERT_SMTP_PASSWORD` | Optionales separates Konto für Warnmeldungen, sofern konfiguriert |

Verwende getrennte Ucon- und UBox-Konten. Für den Mischbetrieb brauchst du beide Schlüsselpaare. Greife pro Konto immer nur mit einem Client zu. Schließe während des Betriebs die Handy-App und stoppe den Dienst vor manuellen Kontozugriffen.

Das installierte Wheel hat **keinen voreingestellten `.env`-Pfad**. Die erzeugte systemd-Unit setzt `TRAILCAM_SECRETS_FILE` auf den absoluten Dateipfad. Verwende bei manuellen Aufrufen `export TRAILCAM_SECRETS_FILE="$INSTALL/config/.env"`. Bei `devices` und `video-jpeg` hat `--secrets-file` Vorrang. Die frühere Variable `UCON_SECRETS_FILE` wird ignoriert. Nur beim Start aus dem Quellcode kommt die `.env` im Wurzelverzeichnis des Repositorys als Vorgabe infrage.

Eine ausdrücklich gewählte Datei muss existieren. Auch leere Werte in der Datei haben Vorrang vor Umgebungsvariablen. Fehlende Schlüssel können im normalen Betrieb aus der Prozessumgebung kommen. `devices` kann fehlende Kontodaten am Terminal abfragen. Die [Offline-Prüfung](#konfiguration-offline-prüfen) erwartet alle benötigten Zugangsdaten in der Datei.

## Globale Einstellungen

### Zeitzone für Fotomails

Setze `timezone = "Europe/Berlin"` (Vorgabe) **vor die erste Tabelle**. Diese IANA-Zeitzone gilt für die Aufnahmezeit in Betreff und Nachricht sowie für den Messzeitpunkt des Empfangssignals im Text. Der Parser lehnt `mail.timezone` und unbekannte Tabellen wie `[retry]` ab. Verwende die folgenden Einstellungen.

### Sprache der E-Mails

Setze `mail_language = "de"` oder `mail_language = "en"` **vor die erste Tabelle**. Weglassen und ausdrückliches `"de"` wählen beide Deutsch. Eine globale Auswahl gilt für alle Kameras, SMTP-Routen und Alarme: Betreffzeilen, Klartext, gruppierte Abschnitte, Videotexte, Fußzeilen und Warnmeldungen. Es gibt keine Auswahl je Kamera, Route oder Alarm und keine Umgebungsvariable oder Befehlsoption. Werkzeuge ohne TOML-Konfiguration behalten den deutschen Standard.

Zulässig sind ausschließlich die exakten kleingeschriebenen Werte `"de"` und `"en"`. Leere Werte, Leerzeichen, andere Groß-/Kleinschreibung, andere Sprachen und Nicht-Textwerte werden ohne Normalisierung abgelehnt. Die [Offline-Prüfung](#konfiguration-offline-prüfen) meldet den Konfigurationsfehler ohne den Eingabewert auszugeben. Der konfigurierte Versand bricht vor Netzwerkzugriff, SMTP-Versand und Schreibzugriffen auf die Warteschlange ab.

Für denselben Aufnahmezeitpunkt lauten die Betreffzeilen beispielsweise `Wildkamera Cam_1 - 15.01.2026 14:52:05 MEZ` auf Deutsch und `Trail camera Cam_1 - 2026-01-15 14:52:05 CET` auf Englisch. Gruppen verwenden deutsch `1 Originalbild`, `2 Originalbilder` und `bis`, englisch dagegen `1 original photo`, `2 original photos` und `to`; die Abschnitte heißen `Bild 1` beziehungsweise `Image 1`. Dateigrößen erscheinen als `264.116 Bytes (258 KiB)` oder `264,116 bytes (258 KiB)`. Fehlende Werte und verschachtelte Wahrheitswerte werden als `unbekannt`, `ja`, `nein` beziehungsweise `unknown`, `yes`, `no` ausgegeben.

Die Sprache lässt IANA-Zone, Zeitumstellungen, den gesonderten Signalzeitpunkt und die Vorrangregel der Footer-Zeitzonen unverändert. Alarmzeiten bleiben mit `+00:00` ausdrücklich in UTC. Gelieferte Namen, Freitext-Markierungen, IDs, Dateinamen, Codes und Prüfsummen werden nicht übersetzt. Nach einem Neustart gilt die Auswahl nur für künftig aufbereitete Nachrichten: Akzeptierte Zustellungen, unklare Versuche, vorhandene Belege und Sperren bleiben unverändert; ein Sprachwechsel löst keinen erneuten Versand aus.

### Warnmeldungen

Setze in `[alerts]` die Option `enabled = true` und starte den Dienst mit `--send-alerts`. Richte unter `[alerts.smtp]` ein eigenes Konto mit `host`, `port`, `from` und `to` ein. Für die Anmeldung kommen `username` und `password_env` hinzu. Erlaubt sind nur `security = "starttls"` (587) oder `"tls"` (implizites SSL/TLS, 465) mit Zertifikatsprüfung. In `[alerts.smtp]` lehnt der Parser `allow_insecure_auth` auch mit dem Wert `false` ab. Alarmbetreffs beginnen deutsch mit `Wildkamera: ...` und englisch mit `Trail camera: ...`. Der manuelle Test heißt `Wildkamera: Test der Fehlerbenachrichtigung` oder `Trail camera: Health alert test`; Störung, Wiederholung, Entwarnung und die Textbeschriftungen folgen derselben globalen Sprache.

- Für Anmelde- und API-Fehler je Anbieter gelten standardmäßig `login_minutes = 15` und `api_minutes = 30`. Eine bestätigte Anmeldesperre bleibt auch ohne weitere Versuche bestehen.
- Wiederholte Fehler beim Herunterladen oder Dekodieren müssen sich über `camera_hours = 24` erstrecken. Eine erfolgreiche UBox- oder passive Ucon-Videosuche auf der SD-Karte beendet die Störung auch ohne Treffer. Eine reine Cloud-Abfrage ohne neue Aktivität reicht dafür nicht.
- Mit `inactivity_warning = true` im Kameraprofil erhältst du nach `inactivity_days = 7` Tagen (1–365) eine Warnung. Dafür muss ein aktueller Aktivitätswert aus der Cloud vorliegen. Inaktivität allein belegt keinen Ausfall.
- `repeat_hours = 24` legt den Abstand zwischen Erinnerungen fest. `retry_minutes = 60` gilt bei gescheitertem Versand mit eindeutigem Ergebnis. `recovery = true` erlaubt eine Entwarnung für eine gemeldete Störung. Bei unklarem Versandstatus wird die Entwarnung nicht wiederholt.

Prüfe die Einstellungen lokal mit `"$INSTALL/.venv/bin/python" -m trailcam_smtp_bridge.health_alerts --config "$INSTALL/config/config.toml"`. Mit `--send-test` versendet das aktivierte Konto eine echte Testnachricht.

### Wiederholungen und Protokolle

| Abschnitt | Vorgaben und Wirkung |
| --- | --- |
| `[download_retry]` | `initial_minutes = 5`, `max_minutes = 360`. Die Wartezeit verdoppelt sich bis zur Obergrenze. Passive SD-Downloads beginnen mit dem doppelten Anfangswert. |
| `[smtp_pacing]` | `interval_seconds = 30` zwischen SMTP-Versuchen der gesamten Warteschlange einschließlich Warnmeldungen. Der Abstand gilt über Neustarts hinweg und ist unabhängig von `--interval`. |
| `[logging]` | `max_mib = 5`, `backups = 5`, `retention_days = 30` für die optionale private Datei unter `--log-file`. Die Unit nutzt standardmäßig journald. `--log-level DEBUG` erfordert eine Datei. |

### Aufbewahrung

Unter `[retention]` gilt standardmäßig `enabled = true`. Die Bereinigung von Bildern und Ereignissen läuft mit `--send` oder `--cleanup`. Bei ausgeschalteter Bereinigung ist `--cleanup` unzulässig.

- `automatic_days = 90` begrenzt die automatische Erfassung, den Download und den Versand nach Aufnahmealter, auch bei deaktivierter Bereinigung. Bei der Bereinigung verfallen ältere offene Aufträge einschließlich pausierter Routen. Auch sicher unversendete Bilder können verfallen. Bei unklarem Versand oder einer Größensperre bleiben die Belege geschützt.
- Die Bereinigung prüft das verwaltete Original oder Basis-JPEG und wartet, bis alle Routen abgeschlossen oder abgelaufen sind. Die Frist `sent_image_hours = 24` aus der Vorlage beginnt mit der **letzten** SMTP-Annahme, auch bei erneutem Versand. Verwende entweder Stunden oder die ältere Angabe `days` (Vorgabe 1). Manuelle Exporte bleiben separat.
- `metadata_days = 90` zählt ab Aufnahme, `delivery_receipt_days = 90` ab Annahme. `incomplete_days = 7` gilt für registrierte unvollständige Versuche. Der Schutz benötigter Belege bleibt bestehen.
- `telemetry_days = 90` begrenzt den Messverlauf. Die Bereinigung läuft beim Start und danach stündlich, unabhängig von der Bildbereinigung und `retention.enabled`.

## Kameraprofile

Beginne mit [`devices --toml`](INSTALLATION.md#kameras-und-uids-ermitteln). Setze in jedem `[[cameras]]`-Block ausdrücklich `name`, `provider`, `uid` und `enabled`. Auch bei deaktivierten Profilen sind nur `provider = "ucon"` und `provider = "ubox"` zulässig. Der Alias muss eindeutig sein (1–64 ASCII-Buchstaben, Ziffern, `_` oder `-`). Die UID muss je Anbieter eindeutig sein. Ohne Angabe gilt `enabled = true`. Der Dienst benötigt mindestens eine aktive Kamera. Das optionale `media_mode` nennt die gewünschte automatische Verarbeitung, getrennt von Kamerafähigkeit und Pfadverfügbarkeit; siehe [Automatischer Medienmodus](#automatischer-medienmodus).

Dieses Beispiel bleibt deaktiviert, bis du die Platzhalter ersetzt, die Uhr geprüft und die Kamera aktiviert hast. Bearbeite bestehende Tabellen direkt.

```toml
[[cameras]]
name = "REPLACE_WITH_ALIAS"
provider = "ucon"
media_mode = "photo"
uid = "REPLACE_WITH_CAMERA_UID"
enabled = false

[cameras.download]
reader = "native"
camera_timezone = "Europe/Berlin"

[[cameras.smtp_routes]]
name = "archive"
host = "smtp.example.invalid"
port = 587
security = "starttls"
from = "sender@example.invalid"
to = "archive@example.invalid"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
max_message_bytes = 10485760
```

Jede aktive Kamera braucht unter `[cameras.download]` den Eintrag `reader = "native"` und die **tatsächliche IANA-Zeitzone der Kamerauhr**. Prüfe diese gesondert. Die Zeitzone der Fotomails und `history --tz` ersetzen sie nicht. Ändere alte SDK-Einstellungen von Hand.

### Automatischer Medienmodus

`media_mode` bezeichnet die **gewünschte Verarbeitung**, nicht die Hardwarefähigkeit. Für beide Provider sind ausschließlich `photo` und `video_jpeg` zulässig, auch bei deaktivierten Profilen und Offline-Prüfungen. Leere Werte, umschließende Leerzeichen, andere Schreibweisen, `auto`, unbekannte Modi, Zahlen, boolesche Werte, Listen und Tabellen sind ungültig. Auch ein falsch platziertes Feld (etwa in `[cameras.download]`, `[cameras.video_jpeg]` oder einer Route) wird abgelehnt.

Konfigurationssyntax und ausführbarer Transport sind getrennt:

| Provider | `media_mode = "photo"` | `media_mode = "video_jpeg"` |
| --- | --- | --- |
| `ucon` | Cloud-Fotoereignis, eindeutige SD-Zuordnung und natives Original (live verifiziert) | Passive Aktivität, geprüfter SD-Clip wird nach Sitzungsende in ein JPEG umgewandelt (live verifiziert mit DL04 und WT08) |
| `ubox` | Geprüftes Typ-3-Original von der SD-Karte (live verifiziert mit DL04; siehe App-Modusgrenze unten) | Geprüfter SD-Clip, nach Sitzungsende in ein JPEG umgewandelt (live verifiziert mit XG-23 und WT08) |

Bei einem aktivierten Profil ohne implementierten Pfad meldet der Worker `reason=path_not_implemented`, bevor Intake, Cursor oder Relay dieser Kamera zugreifen. Es entstehen keine unzustellbaren Aufträge und kein Cursorfortschritt für dieses Profil. Andere Profile laufen weiter, und bereits lokal verifizierte Medien können weiterhin zugestellt werden. Der Lauf meldet einen Fehler. Deaktivierte Profile dürfen jeden gültigen Wunsch enthalten. Die Offline-Konfigurationsprüfung weist ein aktiviertes Profil mit explizitem Wunsch ohne ausführbaren Pfad zurück.

Ohne `media_mode` verarbeitet der Dienst nur fällige Ucon-Cloud-Fotos oder UBox-Clips. Wähle für UBox-Originalfotos ausdrücklich `photo`. Der Dienst wechselt den Modus weder aufgrund der Kameraeinstellung noch bei fehlenden Aufnahmen.

#### Kameranachweise und Verarbeitung sind vier verschiedene Sachverhalte

| Sachverhalt | Bedeutung und Quelle |
| --- | --- |
| Konto und Verbindung | `provider` bestimmt Anmeldung, Sitzung, API, Transporte und den kanonischen Kameraschlüssel `{provider}:{raw_uid}`. Dieselbe rohe UID bleibt unter Ucon und UBox vollständig getrennt. |
| Aufnahmefähigkeiten | Foto und Video werden je kanonischem Kameraschlüssel unabhängig als `confirmed`, `excluded` oder `unknown` geführt. Keine Vererbung über Konto, Modell, Marke, Firmware, Alias oder Listenposition. |
| Aktueller Aufnahmemodus | Zeitlich begrenzte schreibgeschützte Beobachtung wie `photo`, `video` oder `unknown`. Ein Moduswechsel löscht keine bestätigte Fähigkeit. |
| Verarbeitung durch die Bridge | `media_mode` nennt den gewünschten Weg. Der ausführbare Pfad benötigt zusätzlich die passende Ereignisquelle, einen sicheren Leser, Queue, Provider-Sitzung und Refresh. |

Nur ein integritätsgeprüftes eigenständiges Originalfoto oder ein vollständig verifizierter Clip aus einem ohnehin fälligen Abruf bestätigt die entsprechende Fähigkeit genau für diese Kamera. Die Bestätigung erfolgt erst nach den bestehenden Integritätsprüfungen. Ein gelisteter SD-Kandidat, fehlender Eintrag, fehlgeschlagener Abruf, nicht implementierter Leser, manueller Import, SMTP-Beleg, gerendertes JPEG oder Video-Begleitbild reicht nicht. Kein gegenwärtiges Cloud- oder Relay-Feld ist für einen ausdrücklichen Fähigkeitsausschluss freigegeben; fehlende Informationen bleiben daher `unknown` und werden nicht als `excluded` interpretiert.

Der Dienst hält Nachweise zu Fähigkeiten und Aufnahmemodus je Kamera im Arbeitsspeicher. Nach einem Neustart steht der Status wieder auf `unknown`. Für diese Beobachtungen während eines geplanten Abrufs sind keine zusätzlichen Abfragen nötig.

Die optionale [Prüfung mit `devices --check-modes`](INSTALLATION.md#optionale-read-only-kameraprüfung) kann deine Wahl außerhalb des Workers informieren: Sie beobachtet den aktuellen Aufnahmemodus rein lesend und gibt `PHOTO`/`VIDEO` als `yes`/`no`/`unknown` aus, den Ausgabelabels für die internen Zustände `confirmed`/`excluded`/`unknown`. In dieser Version erhält sie keine Mediennachweise; beide Fähigkeiten bleiben daher `unknown` und es wird kein Vorschlag erzeugt. Das erzeugte TOML ergänzt einen auskommentierten `media_mode`-Vorschlag nur, wenn die Fähigkeitsnachweise eindeutig sind (genau eine Fähigkeit bestätigt und die andere ausgeschlossen) und die obige Pfadmatrix für diesen Anbieter einen implementierten Pfad zeigt. Anbieter, Kontotyp oder aktueller Modus allein wählen niemals einen Modus, mehrdeutige oder fehlende Nachweise lassen beide Optionen auskommentiert, und ein ausdrücklicher Bedienerwunsch wird niemals umgedeutet.

Das folgende synthetische Beispiel zeigt zwei Kameras desselben Ucon-Kontos; es ist weder eine Geräteermittlung noch eine Hardwarefreigabe:

| Kamera | Fotofähigkeit | Videofähigkeit | Aktueller Modus | Gewünschte Verarbeitung | Ausführbarer Bridge-Pfad |
| --- | --- | --- | --- | --- | --- |
| A | `confirmed` | `unknown` | `video` | `photo` | Vorhanden: natives Ucon-Original |
| B | `unknown` | `confirmed` | `photo` | `video_jpeg` | Vorhanden: Ucon-SD-Clip zu JPEG |

`provider` bestimmt weiterhin Konto, Portal, Sitzung, Telemetrie und Kameraidentität. `media_mode` fügt keinen Bestandteil zu Queue-, Routen-, Empfänger- oder Ereignisschlüsseln hinzu; gespeicherte Identitäten bleiben unverändert. `[cameras.video_jpeg]` enthält nur Renderparameter und wählt niemals einen Modus. `[cameras.download].reader`, das SMTP-Routenfeld `mode`, `mail_language`, Zeitregeln und Footer bleiben unabhängig. Manuelles `video-jpeg`, `history` und lokale Werkzeuge behalten ihre Funktion; die automatische Verarbeitung filtert manuelle Eingaben oder bestehende Zustellungen nicht zusätzlich.

Die Bridge ändert niemals Kameraeinstellungen und weckt keine Kamera zur Moduserkennung. Bei einem ohnehin geplanten nativen Abruf kann jeder Reader den aktuellen Modus melden, ohne bestätigte Fähigkeiten zu ändern oder ein anderes Medium auszuwählen.

### Ucon-Fotos

Stelle die DEATTI DL04 auf Fotomodus. Der native Leser prüft den Aufnahmemodus während der Verbindung, ohne ihn zu ändern, und warnt bei `capture_mode=video`. Mehrdeutige SD-Treffer stoppen den Lesevorgang. Ein Foto-Kandidat ist ein SD-Standbild (`length == 65535`) mit jedem Auslösercode außer Network Wake (Code 3); das Statusbyte und ein hohes Source-Bit schließen ihn nicht mehr aus. Das angebotene Original darf jeden sicheren ASCII-JPEG-Dateinamen tragen. Beginnt der Name mit einem gültigen `YYYYMMDD_HHMMSS`-Präfix, wird er weiterhin mit der lokalen Sekunde der Kamera verglichen, solange diese eindeutig ist (keine Zeitumstellungs-Falte). Siehe [Zeitpunkt des Versands](OPERATIONS.md#dl04-downloads).

Pro Kamera und Durchlauf lädt der Dienst höchstens ein Original oder einen Clip. Bei `history --download` hat `--batch-limit` Vorrang vor `batch_limit` in `[cameras.download]` und danach vor `batch_limit` in `[download]` (Vorgabe 3, Bereich 1–100). Überschreitet die Zahl der nötigen Downloads die Grenze, bricht der Export vor dem Wecken der Kamera ab.

### Ucon-Videoclips

Mit `media_mode = "video_jpeg"` nutzt die Kamera passive `latest_active_utc`-Aktivität und den gemeinsamen `sd_intake`-Zustand. Bei Fälligkeit öffnet der Dienst eine begrenzte Ucon-P4P/KCP-Sitzung, lädt und prüft einen SD-MP4-Clip, meldet sich ab und erst danach beginnt die vorhandene FFmpeg-Video-zu-JPEG-Verarbeitung. Das erzeugte JPEG kann im selben Durchlauf ohne Warten auf einen Ucon-Cloud-Foto-Cursor zugestellt werden. Repräsentative Live-Prüfungen verifizierten einen SD-PIR-Clip der DL04 mit `CAPTURE_MODE = video` und einen echten PIR-Auslöser der WT08 nach dem Einbinden in Ucon; siehe die [Schema-5-Live-Nachweise](../development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29). Dies ist keine Fähigkeitszusage für andere Modelle.

Ein Ucon-Konto kann eine Kamera mit ausdrücklich gewähltem `photo` und eine weitere mit `video_jpeg` kombinieren. Nur die Foto-Kamera verwendet `cloud_cursors` und Cloud-Ereignisabfragen; die Video-Kamera verwendet `sd_intake` und fragt keine Cloud-Fotoereignisse ab. Ohne `media_mode` bleibt Ucon beim bisherigen Ablauf für fällige Cloud-Fotos. Siehe [automatische Ucon-Videodownloads](OPERATIONS.md#automatische-ucon-videodownloads).

### UBox-Originalfotos

Wähle `media_mode = "photo"` nur für Kameras, die eigenständige Typ-3-Fotos auf der SD-Karte speichern. Der Dienst verlangt eine eindeutige Aufnahme pro Sekunde, schließt Netzwerk-Weckvorgänge (Code 3) aus und speichert das geprüfte JPEG unverändert. Er verwendet keine Begleitbilder, Vorschaubilder oder Videoframes als Ersatz. Eine Live-Prüfung der DL04 in einem UBox-Konto bewahrte ein vorhandenes 5120 × 2880 Typ-3-SD-Original unverändert und stellte eine Fußzeilen-Kopie mit `Event: Photo` / `Ereignis: Foto` sowie `Trigger: PIR` / `Auslöser: PIR` zu. Die getestete UBox-App bietet keinen Foto-Umschalter und setzte die DL04 beim erneuten Einbinden auf Videomodus zurück; XG-23 und WT08 sind reine Videokameras. Siehe die [Schema-5-Live-Nachweise](../development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29).

### UBox-PIR-Clips

Wähle bei XEGA XG-23 und WOLFANG WT08 die bewegungsgesteuerte PIR-Videoaufnahme. Unterstützt werden **5 s / 10 s / 20 s**. Für zwei Einzelbilder und schwachen 4G-Empfang empfehlen wir **10 s**. **24/7-Daueraufnahme (*Vollzeitvideo*) wird nicht unterstützt.** Lange Abschnitte können die Grenzen von 1.800 dekodierten Bildern, 32 MiB oder 45 s Übertragungszeit überschreiten.

In beiden UBox-Modi dient der erste Wert von `latest_active_utc` als Ausgangswert. Mit `--download` kann neue Aktivität oder ein Rückstand je Durchlauf einen [SD-Abruf](OPERATIONS.md#automatische-ubox-downloads) auslösen. Neustarts ohne offene Aufträge wecken die Kamera nicht. Nur Clips benötigen FFmpeg, das nach Sitzungsende startet.

`SELF_ACTIVITY_GRACE_S = 130` Sekunden filtert Eigenaktivität und verzögerte 4G-Ruhezustandsmeldungen etwa 80–110 s nach dem Abmelden, auch nach Suchen ohne Treffer, die im Dauerbetrieb sonst erneute Abfragen auslösen könnten. Bewegungen innerhalb dieses Schutzfensters werden beim nächsten Auslöser durch die 15-minütige Suchüberlappung (`UBOX_OVERLAP_S = 15 * 60`) im Rahmen der Erfassungs- und Aufbewahrungsgrenzen mit erfasst. Der Mindestabstand von 30 Sekunden zwischen Sitzungen bleibt unverändert. Siehe die [Schema-5-Live-Nachweise](../development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29).

### JPEGs aus Videos

Die automatische Umwandlung von Ucon- und UBox-Clips und der manuelle Befehl [`video-jpeg`](OPERATIONS.md#videos-manuell-umwandeln) nutzen `[cameras.video_jpeg]`. Explizite Befehlsoptionen überschreiben die Vorgaben für einen Aufruf.

| Schlüssel und Vorgaben | Wirkung |
| --- | --- |
| `max_panels = 2`, `separator_px = 4` | 1–3 Bilder in voller Auflösung chronologisch untereinander, mit einem schwarzen Trennstreifen von 2–4 Pixeln. |
| `min_score = 0.003`, `secondary_min_ratio = 0.25` | Erfordern zusammenhängende Bewegung und für weitere Bilder eine ausreichende Stärke im Verhältnis zum ersten Treffer. |
| `min_separation_s = 2.0`, `warmup_frames = 2` | Legen den Mindestabstand zwischen Bewegungsspitzen und die Zahl der anfangs übersprungenen Bilder fest. |
| `target_mime_bytes = 7340032` | Die vollständig kodierte MIME-Nachricht bleibt standardmäßig **< 7 MiB**, einschließlich Kopfzeilen, Text, Base64 und Fußzeile. |
| `initial_quality = 85`, `quality_step = 8`, `min_quality = 35` | Die JPEG-Qualität sinkt in Schritten von 8 bis zum Mindestwert 35. Nach jeder Kodierung wird die gesamte Nachricht gemessen. |

Jeder Clip ergibt ein JPEG in einer eigenen E-Mail, auch bei gebündeltem Versand. Siehe [Praxistests zum Videoversand](../development/TEST_EVIDENCE.md#automatic-ubox-clip-intake-and-sqlite-schema-4-2026-12-26). Ohne eindeutige Bewegung wählt der Dienst ein brauchbares Einzelbild. Bei einem Dekodierfehler entfällt der Versand. Automatische Anhänge heißen `YYYYMMDD_HHMMSS_<alias>_video.jpg`. Die Nachricht trägt die Kopfzeile `X-Trailcam-Source-Kind: video-derived`.

Betreff und Text folgen `mail_language`, die Kopfzeile bleibt in beiden Sprachen exakt `X-Trailcam-Source-Kind: video-derived`. Filter für aus Videos erzeugte JPEGs sollen dieses technische Merkmal statt lokalisierter Betreff- oder Textinhalte verwenden. Auch interne Werte wie `video_derived`, `classification` und `fallback_reason` bleiben unverändert.

## Benannte SMTP-Routen

Lege für jedes Ziel einen Block `[[cameras.smtp_routes]]` an, auch bei nur einem Postfach. Jede Kamera braucht eine Route, jede aktive Kamera mindestens eine aktive Route. Der Betreff von Fotomails enthält die Aufnahmezeit und beginnt deutsch mit `Wildkamera <name> - ...` oder englisch mit `Trail camera <name> - ...`. Gebündelte Routen lokalisieren Anzahl der Originalbilder, Bereichswort und Abschnittsüberschriften wie unter [Sprache der E-Mails](#sprache-der-e-mails) beschrieben.

| Schlüssel | Regeln |
| --- | --- |
| `name`, `enabled` | Eindeutiger Routenname je Kamera mit denselben Zeichenregeln wie der Alias. Standardmäßig aktiviert. |
| `host`, `port`, `security` | Server ohne URL-Schema, Port 1–65535. Verwende `"starttls"` (Vorgabe 587), `"tls"` für implizites SSL/TLS (465) oder `"none"` für unverschlüsseltes SMTP (25). Die Werte `"ssl"` und `"plain"` sind ungültig. |
| `from`, `to` | Verwende `from` für den Absender und `to` für den Empfänger, jeweils eine Adresse ohne Anzeigenamen. Doppelte Empfänger innerhalb einer Kamera werden unabhängig von Groß- und Kleinschreibung auch bei deaktivierten Routen abgelehnt. |
| `username`, `password_env` | Für die Anmeldung beide angeben, sonst beide weglassen. `password_env` benennt einen Schlüssel in `config/.env`, etwa `SMTP_PORTAL_PASSWORD`. Er beginnt mit einem ASCII-Buchstaben oder Unterstrich und enthält nur ASCII-Buchstaben, Ziffern und Unterstriche. Der Schlüssel `password` ist auch bei deaktivierten Routen ungültig. |
| `allow_insecure_auth` | Boolescher Wert, Vorgabe `false`. Nur bei `security = "none"` mit `username` und `password_env` ist `true` zulässig. Die Anmeldung über unverschlüsseltes SMTP bleibt gesperrt, bis du ausdrücklich `true` setzt. |
| `mode`, `limit` | Standard ist `"single"`. `"grouped"` bündelt Originale einer Kamera bis `limit` (Vorgabe 3, Bereich 1–10). Die praktische Abnahme des gebündelten Versands steht noch aus. |
| `max_message_bytes` | Standardmäßig **10 MiB = 10.485.760 Byte** für die gesamte kodierte Nachricht. Für das Original-JPEG gilt separat eine Grenze von 16 MiB. Eine kleinere vom Server gemeldete `SIZE`-Grenze gilt ebenfalls. |

### Bildportale von Drittanbietern

Verwende die Route `portal` aus den [Beispielen 2 und 3](../../config/config.example.toml) mit dem Server, Port und den Adressen deines Portals. Belasse `mode = "single"` (Vorgabe) für ein Bild je Nachricht. Teilen sich mehrere Kameras eine Empfängeradresse, setze für jede Portalroute `image_footer = { enabled = true }`, damit du [die Kamera am Bild erkennst](#bildfußzeile).

Nutze möglichst STARTTLS oder TLS mit Zertifikatsprüfung. **Bei unverschlüsseltem SMTP können Dritte auf dem Übertragungsweg Bilder, Metadaten und etwaige Zugangsdaten mitlesen.** Nur wenn der Server kein funktionierendes TLS mit Zertifikatsprüfung bietet und du dieses Risiko akzeptierst, setze `security = "none"` und den Port für unverschlüsseltes SMTP. Verlangt der Server eine Anmeldung, ergänze `allow_insecure_auth = true`, `username` und `password_env = "SMTP_PORTAL_PASSWORD"`. Hinterlege das Passwort unter diesem Schlüssel in `config/.env`. Bei einem Relay ohne Anmeldung lässt du diese drei Angaben weg.

Der separate SMTP-Test und der manuelle Versand aus der Warteschlange verwenden `SMTP_ALLOW_INSECURE_AUTH=true` nur mit `SMTP_SECURITY=none` und `SMTP_USERNAME`. Fehlt der Wert, ist er leer oder lautet er `false`, bleibt der Schutz aktiv. Groß- und Kleinschreibung spielen keine Rolle. Andere Werte sind ungültig. Die Variable gibt keine Anmeldung für Kamerarouten frei.

Unabhängige Portale wie Revierwelt können über diese SMTP-Optionen Bilder empfangen, wenn du den Zielserver und die Zugangsdaten selbst angibst. Die Bridge enthält weder Portalvorgaben noch Zugangsdaten. Siehe [Rechtlicher Hinweis und Abgrenzung](../../README.de.md#rechtlicher-hinweis-und-abgrenzung).

### Routen ändern

Bei der ersten Erfassung speichert der Dienst die aktiven Routennamen und Empfänger für jedes Ereignis. Ein Routenname bleibt auch nach der Bereinigung an sein Postfach gebunden. Verwende für ein neues Postfach einen neuen Namen. Neue Routen gelten für neue Ereignisse. Umbenennen oder Deaktivieren pausiert alte Aufträge, deren Frist weiterläuft. Stelle zur Fortsetzung vor Ablauf den ursprünglichen Namen und Empfänger wieder her. Änderungen an Server, Port oder Verschlüsselung gelten für künftige Versuche. Bei einem neuen Namen für dasselbe Postfach bleiben frühere Annahmen und ungeklärte Versuche berücksichtigt.

## Bildfußzeile

Setze `enabled = true` unter `[cameras.image_footer]` oder gezielt unter `[cameras.smtp_routes.image_footer]` bei einer Route. Standardmäßig ist die Fußzeile aus. Jede Route erbt fehlende Felder einzeln. Für die optionale `timezone` gilt die Reihenfolge Route, Kamerafußzeile, `camera_timezone` und globale Zeitzone.

Der Streifen unter dem vollständigen Bild zeigt Alias, SD-Auslöser, Aufnahmezeit, Akkustand zum Ereignis (bei UBox aus den Gerätedaten) und den letzten Signalwert im Originalformat. Der Auslöser lautet `PIR` bei gespeichertem SD-Ereigniscode 4, `WAKE` bei Code 3, bei jedem anderen gespeicherten Code nur die Zahl, und `-`, wenn kein Code gespeichert ist (etwa bei manuellem `video-jpeg` ohne SD-Inventar). Fehlende Werte erscheinen als `-`. Datumsformat und Zonenkürzel folgen `mail_language`; Alias sowie die kompakten Kennzeichnungen `BAT` und `SIG` bleiben unverändert. Der Mailtext nennt den Messzeitpunkt des Signals separat und ergänzt bei gespeichertem Code eine eigene Auslöserzeile wie `Auslöser: PIR` oder `Auslöser: Code 5`, jeweils in derselben Sprache. Der private Footer-Beleg speichert den Text der tatsächlich versendeten Kopie. Der Dienst aktualisiert die Messwerte für beide Anbieter. In `camera_telemetry_history` wird je Kamera höchstens eine Probe alle 900 Sekunden gespeichert, auch über Neustarts hinweg.

Lokale Originale und Basis-JPEGs bleiben bytegenau erhalten. Native SD-Fotooriginale dürfen **60 Millionen Pixel** erreichen (nur JPEG, höchstens 16 MiB); generische Cloud-Bilder und alle aus Video erzeugten JPEGs behalten die bisherige Grenze von **40 Millionen Pixeln**. Nur die intern erzeugte Footer-Versandkopie darf einschließlich Streifen **66 Millionen Pixel** erreichen; 66 Millionen ist niemals eine Eingabegrenze. Ein Foto, dessen EXIF-Ausrichtung (Tag 274) eine ganze Zahl von 1 bis 8 ist, wird vor dem Anfügen im Speicher ausgerichtet; der aufrechte Streifen steht unter der vollständigen Szene. Die Kopie enthält keine Orientierungs-, GPS- oder XMP-Metadaten, sodass keine clientseitige Drehung nötig bleibt. Ein fehlender Tag oder der Wert 1 lässt die Szene unverändert. Ungültige oder unlesbare Ausrichtungswerte, ein Darstellungs- oder Prüffehler oder eine ausgerichtete Leinwand über 66 Millionen Pixeln (etwa ein sehr breites Panorama) lassen die betroffene Nachricht unversendet. Nach fünf Minuten versucht der Dienst die Aufbereitung erneut, ohne das Bild neu herunterzuladen oder die Fußzeile stillschweigend wegzulassen. Unabhängig von den Pixelgrenzen gelten die JPEG-Bytegrenzen (16 MiB je SD-Original, 8 MiB je Cloud-Bild) und die serialisierte `max_message_bytes` (standardmäßig 10 MiB einschließlich Transferkodierung).

## Konfiguration offline prüfen

Führe den Befehl im passenden Quellverzeichnis mit dem installierten Interpreter und dem Pfad `INSTALL` aus der [Installation](INSTALLATION.md) aus.

```bash
PYTHONPATH="$PWD/src" "$INSTALL/.venv/bin/python" -B deploy/config_compatibility.py \
    --config "$INSTALL/config/config.toml" --secrets "$INSTALL/config/.env"
```

Die Prüfung kontrolliert Syntax, Profile, den exakten Wert von `mail_language` und erforderliche Dateieinträge ohne Schreibzugriff auf die Warteschlange oder Netzwerkverkehr. Ungültige oder falsch platzierte Sprachschlüssel werden auch in deaktivierten Profilen abgelehnt; der eigenständige Alarmparser verwendet denselben Validator für den oberen Block, ohne ein Kameraprofil zu verlangen. Ob die Kennwörter stimmen und die Zustellung funktioniert, zeigt erst der Betrieb. Beginne mit einem [Testlauf im Vordergrund](OPERATIONS.md#testlauf-und-dauerbetrieb).
