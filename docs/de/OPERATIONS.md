[English](../en/OPERATIONS.md) | Deutsch

# Betrieb

Verwende das Installationskonto und das passende Quellverzeichnis. Pro Warteschlange darf nur ein Prozess schreiben und pro Anbieterkonto nur ein Client aktiv sein. Schließe die Handy-Apps. Führe vor dem ersten Netzwerkzugriff des Dienstes die [Offline-Prüfung](CONFIGURATION.md#konfiguration-offline-prüfen) durch.

## SQLite-Schema 4

Beginne mit einer **neuen Warteschlange** (`user_version = 4`). Eine direkte Umstellung von Schema 1, 2 oder 3 ist nicht möglich. Bewahre die alte Installation mit Datenbank, Medien und Konfiguration zusammen auf. Kläre offene Versandfälle mit der passenden Programmversion. Stoppe den alten Dienst, bevor du dieselben Konten wieder nutzt. Da der neuen Warteschlange frühere Versandbelege fehlen, können sich überschneidende Exporte zu Duplikaten führen.

## Testlauf und Dauerbetrieb

Passe `INSTALL` bei Bedarf an. Die Bash-Variablen gelten für die weiteren Beispiele. Die letzte Zeile fragt die Cloud der aktivierten Anbieter einmal tatsächlich ab.

```bash
umask 077
INSTALL="$HOME/trailcam-smtp-bridge"
CLI="$INSTALL/.venv/bin/trailcam-smtp-bridge"
CONFIG="$INSTALL/config/config.toml"
DB="$INSTALL/data/events.sqlite3"
MEDIA="$INSTALL/media"
export TRAILCAM_SECRETS_FILE="$INSTALL/config/.env"
"$CLI" --config "$CONFIG" --queue-db "$DB" --output-dir "$MEDIA" --cycles 1
```

Ohne `--download`, `--send` und `--send-alerts` beschränkt sich der Netzwerkzugriff auf die Cloud-Abfrage. Der Dienst legt trotzdem Warteschlange und Sperrdatei an, speichert Ereignisse und Messwerte und kann den Messverlauf bereinigen. Für eine rein lokale Prüfung genügt `"$CLI" --help`.

Starte den Dauerbetrieb erst, wenn du auf die Kameras zugreifen und E-Mails versenden möchtest. Dieser Befehl aktiviert alle drei Funktionen. Beende ihn mit Strg+C, bevor du den Dienst über systemd startest.

```bash
"$CLI" --config "$CONFIG" --queue-db "$DB" --output-dir "$MEDIA" \
    --loop --interval 60 --download --send --send-alerts
```

- Wähle `--cycles` (1–1.000, Vorgabe 1) oder `--loop`. Das Intervall beträgt 10–900 Sekunden, standardmäßig 60. Ein langsamer Durchlauf kann länger dauern.
- `--download` erlaubt Kamerazugriffe. `--send` erlaubt den Versand fälliger Bilder einschließlich früherer Aufträge und die [Bereinigung](CONFIGURATION.md#aufbewahrung). Mit `--cleanup` kannst du die Bereinigung auch ohne Versand anfordern. `--send-alerts` setzt zusätzlich [aktivierte Warnmeldungen](CONFIGURATION.md#warnmeldungen) voraus.
- Nutze `--resume-login ucon` oder `--resume-login ubox` erst nach Korrektur der gesperrten Zugangsdaten. Die Option ist wiederholbar und hebt nur für den genannten Anbieter die Sperre und die Wartezeit bis zum nächsten Versuch auf. Andere Anbieter arbeiten unabhängig weiter.

## Systemd

Erzeuge im Quellverzeichnis **eine** der beiden Varianten. Die Befehle geben nur den Text der Unit aus. Setze für die System-Unit `SERVICE_USER` auf das vorhandene Installationskonto ohne Root-Rechte.

```bash
python3 -m deploy.systemd_unit --directory "$INSTALL" --mode user
python3 -m deploy.systemd_unit --directory "$INSTALL" --mode system --user "$SERVICE_USER"
```

Beide Varianten fragen die Cloud fortlaufend ab. Ergänze die gewünschten Optionen `--download`, `--send` und `--send-alerts` **beim Erzeugen der Unit**. Speichere für eine Benutzer-Unit die geprüfte Ausgabe unter `~/.config/systemd/user/trailcam-smtp-bridge.service`. Mit `loginctl enable-linger "$SERVICE_USER"` kann die Administration den Betrieb nach der Abmeldung und den Start beim Hochfahren ermöglichen.

```bash
systemctl --user daemon-reload
systemctl --user enable --now trailcam-smtp-bridge.service
systemctl --user status trailcam-smtp-bridge.service
journalctl --user -u trailcam-smtp-bridge.service -n 50
```

Bei der Systemvariante installiert die Administration die Unit unter `/etc/systemd/system/` und verwendet dieselben Befehle ohne `--user`. **Vor der Wartung** führe `systemctl --user disable --now trailcam-smtp-bridge.service` aus (bei der Systemvariante entsprechend anpassen). Stoppe alle weiteren schreibenden Prozesse und verhindere automatische Neustarts. Aktiviere den Dienst erst nach erfolgreicher Prüfung wieder.

Die erzeugten Units erfordern `install-info.json`. Die negativen `ConditionPathExists=`-Bedingungen prüfen die absoluten Pfade zu `.maintenance-in-progress` und `.maintenance-in-progress.pending`. Wenn eine der Dateien vorhanden ist, gehe vor dem Start nach der [Anleitung für unterbrochene Wartung](#unterbrochene-wartung) vor.

## Versand und Wiederholungsversuche

### DL04-Downloads

Vor dem Download wartet der Dienst, bis die Cloud-Abfrage mehr als vier Sekunden über den Aufnahmezeitpunkt hinausreicht. Nach dem Download muss eine erfolgreiche Abfrage den gespeicherten Zeitpunkt des Versuchs überschreiten. Ein geprüftes Original kann deshalb nach dem ersten Durchlauf noch auf den Versand warten. Lass den Dienst mit derselben Warteschlange weiterlaufen. Mehrdeutige Ereignisse oder unvollständige SD-Listen verhindern den Versand. Bewahre Belege und Original zur Prüfung auf. Ein Vorschaubild ersetzt kein geprüftes Original.

### Automatische UBox-Clips

Bei [eingestellter PIR-Aufnahme](CONFIGURATION.md#ubox-pir-clips) bleiben ausstehende Aufträge über Neustarts und Fehler hinweg erhalten. Ist eine Route verfügbar, kann der Dienst je fälligem Durchlauf den ältesten offenen Clip laden. Zwischen zwei Sitzungen liegen mindestens 30 Sekunden. Die SD-Suche überlappt die vorherige Suche um bis zu 15 Minuten, begrenzt durch Erfassungsbeginn und Aufbewahrungsfrist. Sie endet 60 Sekunden nach dem Zeitpunkt der Abfrage. Die Aktivitätsmeldungen garantieren keine lückenlose Erfassung.

Das erzeugte JPEG kann noch im selben Durchlauf versendet werden. Für automatische SMTP-Wiederholungen genügt das gespeicherte Basis-JPEG ohne neue Kameraverbindung. Nach dem letzten Clip oder einer Suche ohne Treffer versucht der Dienst, den Ausgangswert für die Aktivität zu aktualisieren.

### Automatische UBox-Originalfotos

Mit [`media_mode = "photo"`](CONFIGURATION.md#ubox-originalfotos) lädt dieselbe passive Meldung und dieselbe begrenzte Sitzung ein verifiziertes Typ-3-SD-Original statt eines Clips. Auslöser, 30-Sekunden-Sitzungsabstand, Neustartfestigkeit und Deduplizierung je Sekunde entsprechen dem Clip-Pfad; pro Kamera und Durchlauf wird höchstens ein Original gespeichert. Der Pfad ist offline verifiziert, auf den Referenzgeräten aber nicht live verifiziert, und kann die Kamera wecken sowie Batterie und mobiles Datenvolumen verbrauchen.

Foto- und Video-Fälligkeit werden getrennt verfolgt: Ein Wechsel von `media_mode` verbraucht oder weckt keine offene Arbeit des anderen Modus mehr. Offene Foto-Sekunden bleiben bei der Rückkehr zum Fotomodus ohne neue Bewegung fällig, und eine offene Clip-Serie weckt niemals den Fotomodus. Findet eine Suche ein leeres Inventar, holt eine begrenzte Nachprüfung (am aktuellen echten Hinweis verankert, höchstens 180 Sekunden) verspätet sichtbare SD-Daten nach, ohne in einer Schleife zu laufen. Aktivität zwischen Liste und Sitzungsende übersteht Neustart und fehlgeschlagenen Refresh; doppelte Hinweise löschen oder vervielfachen keine Arbeit. Der Refresh-Hinweis der abschließenden Kamera wird erst nach deren Abschluss ausgewertet, während Telemetrie und andere Kameras unverändert weiterlaufen. Ein identischer Hinweis nach nachgewiesener Verarbeitung verursacht keine zusätzliche Sitzung; ein neuerer Medienstempel deckt keinen älteren unverarbeiteten Hinweis ab. Ein dauerhaft ungültiger Kandidat wird nach drei protokollierten Versuchen übersprungen, damit die nächste zulässige Sekunde verarbeitet wird. Ein vorübergehender Fotofehler wird nur im Fotomodus wiederholt und löst weder im Videomodus noch bei fehlendem `media_mode` eine Sitzung aus; Legacy-Transportwiederholungen für Video bleiben fällig. Nur ein vollständig validiertes, gespeichertes Original bestätigt die Fotofähigkeit; eine leere Suche, ein Begleit-JPEG oder eine fehlgeschlagene Übertragung bestätigt nichts.

### SMTP-Belege

Fällige Warnungen haben Vorrang. Beim Bildversand wechseln sich die verfügbaren Kameras und Routen ab. Pro Runde gibt es höchstens einen Versuch je Ziel. Jede Route hat eigene Belege und Wartezeiten. Scheitert der Verbindungsaufbau eindeutig, pausiert die Route fünf Minuten. Die Wartezeit verdoppelt sich bis auf eine Stunde. Eine kleinere `SIZE`-Angabe des Servers kann Gruppen aufteilen und wird bis zu 24 Stunden berücksichtigt.

Die SMTP-Annahme bestätigt die Übergabe an den Server. Prüfe Posteingang oder Portal gesondert. Bei unklarem Ausgang oder einem Fehler beim Speichern der Annahme erhält die gesamte Nachricht den Status `uncertain`. Für diese Kamera bleibt das Postfach auch unter anderen Routennamen gesperrt. Andere Ziele können weiterlaufen. [Prüfe die Message-ID](#unklare-zustellung), bevor du erneut sendest.

## Manuelle Befehle

Stoppe zuerst den Dienst. Halte Ausgaben, Exporte, Dateinamen und Kennungen privat. Jeder Unterbefehl unterstützt `--help`.

### Kameras suchen

[`devices --provider ucon` oder `devices --provider ubox`](INSTALLATION.md#kameras-und-uids-ermitteln) liest die Geräteliste ausschließlich aus der Cloud. `--toml` gibt deaktivierte Profile aus. Das optionale [`--check-modes`](INSTALLATION.md#optionale-read-only-kameraprüfung) prüft zusätzlich jede Kamera rein lesend über eine begrenzte serielle Sitzung; dabei können Kameras aufwachen und Batterie sowie Mobilfunkdaten verbrauchen, also stoppe vorher den Worker und schließe die Provider-App. Erreichbare Ergebnisse bleiben bei kameraindividuellen Fehlern erhalten, ein technischer Teilfehler endet mit einem Status ungleich null und einer bereinigten `stderr`-Zusammenfassung, und die `--toml`-Ausgabe auf stdout bleibt parsbar. Sitzungen beginnen nur, solange eine konservative Grenze von 120 Sekunden pro Sitzung in die verbleibende 30-Minuten-Frist passt; ein Bedienerabbruch wird an Phasengrenzen, an der Sendegrenze der Reader vor der Inventaranfrage und unmittelbar vor der regulären Ausgabe beachtet, endet nach dem Cleanup mit 130 und gibt keine regulären Ergebnisse aus. Halte die gesamte Ausgabe privat.

### Ältere Aufnahmen exportieren und senden

`history` unterstützt **nur Ucon**. Setze `CAMERA` auf den konfigurierten Alias sowie `FIRST` und `LAST` auf das erste und letzte Datum im Format `YYYY-MM-DD`. Beide Tage zählen mit. Schon die Vorschau kann Ucon kontaktieren.

```bash
"$CLI" history --config "$CONFIG" --queue-db "$DB" --camera "$CAMERA" \
    --from "$FIRST" --to "$LAST" --tz Europe/Berlin
```

Ergänze `--download --output-dir "$EXPORT_PARENT"` für einen neuen privaten Export mit Manifest. Geprüfte lokale Kopien können wiederverwendet werden. Für fehlende Dateien kann die Kamera geweckt werden. Begrenze die Zahl der Downloads mit `--batch-limit`. Bei einem Fehler kann ein unvollständiger Export zurückbleiben.

Ergänze beim Download `--send` für alle aktiven Routen oder zusätzlich `--route "$ROUTE"` für ein bestimmtes Ziel. Vor dem Versand prüft der Dienst die Ergebnisse einer eigenen aktuellen Cloud-Abfrage, den vollständigen Export und die einzelnen Ziele. `--resend` erlaubt den erneuten Versand bereits angenommener Bilder, `--allow-unknown-history` den Versand bei fehlender Historie. Beides kann Duplikate verursachen. Ungeklärte Versandfälle bleiben gesperrt.

### Unklare Zustellung

Prüfe automatische und historische Versandversuche für beide Anbieter offline. Das funktioniert auch bei deaktivierten Kameras.

```bash
"$CLI" resolve --config "$CONFIG" --queue-db "$DB" --camera "$CAMERA"
```

Filtere mit `--kind automatic` oder `--kind historical` und bei Bedarf `--route "$ROUTE"`. Ergänze nur bei eindeutigen Belegen für die gesamte Nachricht `--message-id "$MESSAGE_ID"` und `--decision accepted` oder `--decision not-submitted`. Bestätige die Entscheidung exakt wie am Terminal angegeben. Bei automatischen Nachrichten ist ein Belegverweis ohne vertrauliche Daten nötig. Ein leerer Posteingang allein ist kein Nachweis. Eine nachweislich ausgebliebene Annahme kann noch gültige automatische Aufträge wieder freigeben. Der Befehl selbst versendet keine E-Mail.

### Videos manuell umwandeln

Setze `CLIP` auf eine private reguläre MP4-Datei und `JPEG` auf eine neue Zieldatei. Für eine lokale Umwandlung ohne Netzwerkzugriff genügt `"$CLI" video-jpeg --clip "$CLIP" --output "$JPEG" --max-panels 2`.

Für den Versand über die Warteschlange gib bei beiden Anbietern die Aufnahmezeit in Unix-Sekunden als `CAPTURE_UTC` an. Dieses Beispiel **schreibt in die Warteschlange** und prüft die MIME-Nachricht ohne Versand. Bewahre den Eingabeclip bis zur Zustellung unverändert auf. Ein späterer Dienstlauf mit `--send` kann das Bild versenden.

```bash
"$CLI" video-jpeg --clip "$CLIP" --config "$CONFIG" --queue-db "$DB" \
    --output-dir "$MEDIA" --camera "$CAMERA" --capture-utc "$CAPTURE_UTC"
```

Ergänze für sofortigen Versand `--send` und bei Bedarf zur Zielauswahl `--route "$ROUTE"`. Siehe [Videoeinstellungen](CONFIGURATION.md#jpegs-aus-videos).

## Protokolle und lokale Daten

Die Unit protokolliert in journald. Für eine zusätzliche Datei im Vordergrund verwende `--log-file "$INSTALL/logs/service.log" --log-level INFO`. `DEBUG` erfordert diesen Dateinamen in einem privaten Verzeichnis mit `0700`. Die [Dateirotation](CONFIGURATION.md#wiederholungen-und-protokolle) ist unabhängig von der Aufbewahrung im Journal.

Stoppe nach einem Speicherausfall alle schreibenden Prozesse und sichere die vorhandenen Dateien. Eine Vorschau des Abgleichs erhältst du mit `"$INSTALL/.venv/bin/python" -m trailcam_smtp_bridge.media_retention --config "$CONFIG" --queue-db "$DB" --output-dir "$MEDIA" --reconcile-originals`. Prüfe das Ergebnis vor dem Einsatz von `--apply`. Nur geeignete unversendete Ereignisse können wieder vorgemerkt werden. Vorhandene Daten und bisherige Belege bleiben erhalten.

## Sicherung und Wiederherstellungsprobe

Führe die Wartung im geprüften Quellverzeichnis mit einem externen Python-Interpreter aus. Stoppe alle schreibenden Prozesse. Die Datensicherung setzt eine initialisierte Warteschlange mit Schema 4 und deren Sperrdatei voraus. Prüfe eine abgeschlossene, noch unbenutzte Installation mit `python3 -m deploy.program_backup inspect-fresh --directory "$INSTALL"`.

Behandle sämtliche Sicherungen wie Zugangsdaten. Wähle neue Ziele unter einem privaten Verzeichnis außerhalb der Installation. Bewahre eine geprüfte Kopie auf einem separaten Datenträger auf. Dieses Beispiel erstellt und prüft beide Sicherungen und erprobt die Wiederherstellung aus der vollständigen Datensicherung.

```bash
SAVE="$(mktemp -d "$HOME/trailcam-backup.XXXXXXXX")"
python3 -m deploy.state_backup create-installation --directory "$INSTALL" --destination "$SAVE/state"
python3 -m deploy.state_backup verify --backup "$SAVE/state"
python3 -m deploy.state_backup rehearse --backup "$SAVE/state" --destination "$SAVE/rehearsal"
python3 -m deploy.program_backup save --directory "$INSTALL" --destination "$SAVE/program"
python3 -m deploy.program_backup verify --backup "$SAVE/program"
```

- Die Datensicherung enthält Konfiguration, Zugangsdaten, SQLite-Datenbank und verwaltete Medien. Die Programmsicherung enthält das genaue ZIP und die Installationsdaten. Sichere externe Exporte separat. Protokolle und virtuelle Umgebung sind in keiner der beiden Sicherungen enthalten.
- Mit `--without-media` prüft die Sicherung weiterhin die referenzierten Quelldateien. Verwende zur Prüfung der Teilsicherung `--allow-without-media`. Bilder lassen sich damit nicht wiederherstellen und eine vollständige Probe ist nicht möglich.
- Die Probe kopiert nur Medien und `events.sqlite3.inert`. Die ursprünglichen absoluten Pfade bleiben erhalten. Sie aktiviert oder überschreibt keine Installation. Unterhalb des Medienverzeichnisses sind zusätzliche Einhängepunkte einschließlich Bind-Mounts unzulässig. Kläre vor der Sicherung ungewisse historische Versandversuche und unterbrochene Bereinigungen.

## Updates und Rollback

Verwende einen anderen geprüften Commit mit Schema 4. Stoppe alle schreibenden Prozesse, prüfe die Sicherung und führe im neuen Quellverzeichnis die [Konfigurationsprüfung](CONFIGURATION.md#konfiguration-offline-prüfen) aus. Beim erneuten Aufbau können Paketdownloads nötig sein. Führe die Schritte einzeln aus und brich bei Fehlern ab.

**Vor dem Update älterer Routen** ersetze jeden `password`-Eintrag in der TOML-Datei durch einen Verweis mit `password_env` und verschiebe den Wert nach `config/.env`. Prüfe auch deaktivierte Beispiele. Behalte für ausstehende Zustellungen die bisherigen Routennamen und Empfänger bei. Ältere Versionen lehnen den neuen Schlüssel `allow_insecure_auth` ab. Prüfe deshalb vor einem Rollback die Kompatibilität. Versionen ohne konfigurierbare Mailsprache lehnen auch den oberen Schlüssel `mail_language` als unbekannt ab: Entferne diesen Schlüssel **vor einem Rollback auf eine solche Version** aus der übernommenen Konfiguration. Aktuelle Versionen verwenden ohne den Schlüssel Deutsch als Standard; setze den gewünschten Wert nach einem erneuten Upgrade wieder ein. Vorhandene Zustellbelege bleiben erhalten.

1. **Vorbereiten.** Lege eine neue Gruppe `backups/update-NAME` an. Dieser Schritt stellt die neue Version bereit und sichert das alte Programm und die Daten. Starte die bereitgestellte Kopie niemals direkt.

   ```bash
   REF_PY="$(command -v python3)"
   COMMIT="$(git rev-parse --verify 'HEAD^{commit}')"
   BUILD="$(mktemp -d "$HOME/trailcam-build.XXXXXXXX")"
   BUNDLE="$BUILD/application.zip"
   SHA256="$(bash deploy/build-local.sh "$REF_PY" "$BUNDLE")"
   GROUP="$INSTALL/backups/update-$COMMIT"
   bash update.sh --directory "$INSTALL" --bundle "$BUNDLE" --commit "$COMMIT" \
       --sha256 "$SHA256" --destination "$GROUP"
   ```

2. **Anwenden.** Führe `bash update.sh --apply --directory "$INSTALL" --prepared "$GROUP"` aus. Das Skript sichert die Daten unter der Warteschlangensperre erneut, prüft die Kompatibilität und baut das Programm am endgültigen Pfad auf.
3. **Nur bei Bedarf zurückwechseln.** Setze `NEW_GROUP` auf einen freien Pfad `$INSTALL/backups/update-NAME`. Führe mit der aktuell angewandten Gruppe `bash update.sh --rollback --directory "$INSTALL" --source "$GROUP" --destination "$NEW_GROUP"` aus. Die vorherige kompatible Programmversion nutzt weiterhin die aktuelle Konfiguration, Datenbank, Medien und Belege. Eine ältere Warteschlange kann Doppelversand verursachen.

Bei Vorbereitung und Rollback erlaubt `--without-media` ausdrücklich eine Teilsicherung. Nach erfolgreichem Update oder Rollback bleiben die aktuelle Gruppe und die beiden jüngsten weiteren geprüften Gruppen erhalten. Manuelle, unvollständige oder veränderte Gruppen bleiben bestehen. Prüfe das Ergebnis vor dem Neustart.

### Unterbrochene Wartung

Bleibt `.maintenance-in-progress` oder die zugehörige `.pending`-Datei zurück, **lass den Dienst gestoppt**. Ermittle die betroffene Gruppe aus der Sperrdatei und den Update-Unterlagen. Bei einem unterbrochenen Rollback ist es die neue Zielgruppe. Setze `GROUP` auf diese Gruppe und führe außerhalb der Installation `bash update.sh --recover --directory "$INSTALL" --prepared "$GROUP"` aus. Die Wiederherstellung prüft das vorherige Programm, die aktuelle Datenbank und die Medien, bevor sie die Startsperre aufhebt. Lösche die Sperrdatei nie von Hand. Schlägt die Wiederherstellung fehl, bewahre die Gruppe auf und lass die Installation inaktiv.

## Deinstallation

Deaktiviere die Unit, stoppe alle schreibenden Prozesse und prüfe eine externe Sicherung. Führe die Befehle außerhalb der Installation aus. Entferne externe Unit-Dateien separat.

| Ziel | Befehl |
| --- | --- |
| Vorschau | `bash uninstall.sh --directory "$INSTALL"`. Ergänze `--purge` für die Vorschau der vollständigen Löschung. |
| Laufzeitumgebung entfernen und private Daten, Sicherungen und Programmpakete behalten | `bash uninstall.sh --directory "$INSTALL" --execute` |
| Gesamte Installation einschließlich Zugangsdaten und interner Sicherungen endgültig löschen | `bash uninstall.sh --directory "$INSTALL" --purge --execute --confirm-directory "$INSTALL"` |

Die vollständige Löschung erfordert den exakten kanonischen absoluten Pfad und einen Verzeichnisbaum ohne weitere Einhängepunkte. Sie ist auch nach einer Deinstallation mit Datenerhalt möglich. Bewahre ein bei einem Abbruch entstandenes Quarantäneverzeichnis zur Prüfung auf.

## Fehlerbehebung

| Symptom | Maßnahme |
| --- | --- |
| Anmeldung nach Neustart gesperrt (`20005`) | Korrigiere die Zugangsdaten, beende andere Clients und ergänze bei einer einzelnen Abfrage im Vordergrund `--resume-login ucon` oder `--resume-login ubox`. |
| Zugangsdaten fehlen | Prüfe `TRAILCAM_SECRETS_FILE`, Eigentümer und Dateirechte. Erzeuge alte Units neu und wiederhole die [Offline-Prüfung](CONFIGURATION.md#konfiguration-offline-prüfen). |
| UBox meldet `video_decode` | Prüfe `ffmpeg -version` und HEVC-Unterstützung mit dem Dienstkonto. Ausstehende Aufträge werden nach einer Wartezeit erneut versucht. |
| Zusätzliche UBox-Abfrage mit `downloaded=0` | Die 4G-Kamera kann den Wechsel in den Ruhezustand 80–110 s nach dem Abmelden melden. Prüfe den [PIR-Modus](CONFIGURATION.md#ubox-pir-clips) und schalte die nicht unterstützte 24/7-Aufnahme aus. |
| Bilder fehlen im Portal oder lassen sich keiner Kamera zuordnen | Prüfe die Empfängeradresse und verwende `mode = "single"`. Aktiviere bei einer gemeinsamen Adresse die [Bildfußzeile](CONFIGURATION.md#bildfußzeile). |
| TLS-Fehler oder Warnung vor unverschlüsseltem SMTP | Prüfe Server, Port und Zertifikat. Die Warnung nennt nur `<camera>/<route>` und kennzeichnet unverschlüsselte Anmeldungen. Prüfe die [Einstellungen für Bildportale von Drittanbietern](CONFIGURATION.md#bildportale-von-drittanbietern), bevor du unverschlüsseltes SMTP aktivierst. |
| `smtp_oversize` | Vergleiche die vollständige MIME-Größe mit `max_message_bytes` und der `SIZE`-Angabe des Servers. Bei Videos wird die Qualität bereits bis zum eingestellten Mindestwert reduziert. Bewahre die gesperrte Datei und ihren Beleg auf. Spätere Bilder können weiter versendet werden. |
| Wartung blockiert den Start | Lass alle schreibenden Prozesse gestoppt und nutze die [geprüfte Wiederherstellung](#unterbrochene-wartung) mit der passenden Gruppe. |
