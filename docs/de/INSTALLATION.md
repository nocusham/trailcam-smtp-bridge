[English](../en/INSTALLATION.md) | Deutsch

# Installation

## Voraussetzungen

Verwende Linux x86-64 und ein Konto ohne Root-Rechte. Diesem Konto gehört die Installation, unter ihm läuft später der Dienst. Du brauchst Python 3.12 oder neuer mit `venv` und `pip`, IANA-Zeitzonendaten, Bash, Git, `tar` und `sha256sum`. Nur wenn es für `kcp` kein passendes Wheel gibt, sind ein C-Compiler und die passenden Python-Entwicklungsheader nötig. Beim Erstellen und Installieren können Pakete heruntergeladen werden.

Für die automatische Verarbeitung von Ucon- und UBox-Clips muss der Dienst das Systemprogramm `ffmpeg` über seinen `PATH` finden. Die getesteten Kameras benötigen einen HEVC-Decoder. Prüfe mit `ffmpeg -version` unter dem Dienstkonto, ob FFmpeg verfügbar ist.

## Private Installation aus dem Quellcode

Beim [Quellcode-Modell (Option 1)](../development/RELEASE_ROADMAP.md#private-dl04-source-builds) gibt es keine öffentlichen Release-ZIPs oder Release-Tags. Halte Quellverzeichnis, erzeugtes ZIP und Installation getrennt. Wenn du das Repository schon im Schnellstart geklont hast, überspringe den ersten Block.

```bash
git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src
cd trailcam-src
git rev-parse HEAD
git status --porcelain
```

Vergleiche die vollständige Commit-ID mit der geprüften Version. Beginne im unveränderten Quellverzeichnis. `python3` muss auf den gewünschten Interpreter zeigen. Nutze für [Schema 5](OPERATIONS.md#sqlite-schema-5) ein neues Verzeichnis. Die Vorgabe ist `~/trailcam-smtp-bridge`. Das übergeordnete Verzeichnis muss existieren. Das Installationsprogramm lehnt vorhandene Ziele ab, auch leere Verzeichnisse und symbolische Links ohne gültiges Ziel.

```bash
INSTALL="$HOME/trailcam-smtp-bridge"
(
    set -euo pipefail
    umask 077
    REF_PY="$(command -v python3)"
    COMMIT="$(git rev-parse --verify 'HEAD^{commit}')"
    test -z "$(git status --porcelain)"
    if [[ -e "$INSTALL" || -L "$INSTALL" ]]; then
        printf '%s\n' 'Choose an unused installation path.' >&2
        exit 1
    fi
    BUILD="$(mktemp -d "$HOME/trailcam-build.XXXXXXXX")"
    BUNDLE="$BUILD/application.zip"
    SHA256="$(bash deploy/build-local.sh "$REF_PY" "$BUNDLE")"
    printf 'Commit %s\nZIP %s\nSHA-256 %s\n' "$COMMIT" "$BUNDLE" "$SHA256"
    PYTHON="$REF_PY" bash install.sh --bundle "$BUNDLE" --commit "$COMMIT" \
        --sha256 "$SHA256" --directory "$INSTALL"
    python3 -m deploy.program_backup inspect-fresh --directory "$INSTALL"
)
```

Das Skript baut das ZIP aus dem eingecheckten Stand `HEAD`. Bewahre die ausgegebene Prüfsumme zusammen mit genau diesem ZIP und der Commit-ID auf. Ein erneuter Build kann eine andere Prüfsumme ergeben. Das Installationsprogramm prüft das Paket und lädt die festgelegten Abhängigkeiten separat. Führe `inspect-fresh` vor der ersten Änderung und vor dem ersten Start aus. Prüfe bei einem Abbruch das unvollständige Ziel und wähle für den nächsten Versuch einen freien Pfad.

**Der Dienst bleibt gestoppt.** Die Installation greift weder auf Anbieter noch auf Kameras zu und versendet keine E-Mails. Bewahre das passende Quellverzeichnis und einen Python-Interpreter außerhalb der Installation für die Wartung auf. Setze `INSTALL` in jeder neuen Shell wieder auf den absoluten Installationspfad.

## Private Verzeichnisse und Dateien

| Relativ zu `$INSTALL` | Rechte | Inhalt |
| --- | --- | --- |
| `.venv/`, `config/` | `0700` | Laufzeitumgebung und private Einstellungen |
| `data/`, `media/`, `logs/` | `0700` | Warteschlange und Sperrdatei ab der ersten Nutzung, verwaltete Bilder und optionale Protokolle |
| `backups/`, `artifacts/` | `0700` | Sicherungsgruppen und aufbewahrtes Programmpaket |
| `config/config.toml`, `config/.env` | `0600` | Kamera- und Versandeinstellungen, Zugangsdaten |
| `install-info.json`, `artifacts/current.zip` | `0600` | Installationsnachweis und genau das installierte ZIP |

Auch das Installationsverzeichnis selbst hat die Rechte `0700`. Halte den gesamten Verzeichnisbaum aus der Versionsverwaltung heraus.

## Kameras und UIDs ermitteln

Trage nur die benötigten [Zugangsdaten](CONFIGURATION.md#zugangsdaten) ein. Stoppe laufende Dienste für das jeweilige Konto und schließe die zugehörige Handy-App. Führe für jedes deiner Konten den passenden Befehl aus.

```bash
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ucon \
    --secrets-file "$INSTALL/config/.env" --tz Europe/Berlin
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ubox \
    --secrets-file "$INSTALL/config/.env" --tz Europe/Berlin
```

Ohne `--check-modes` meldet sich `devices` an und liest ausschließlich die Geräteliste aus der Cloud. Der Befehl braucht weder TOML-Datei noch Warteschlange, öffnet keine Relay-Verbindung, weckt keine Kamera und versendet keine E-Mails. `--tz` bestimmt die Zeitzone für die Anzeige der letzten Aktivität. Da dieser Befehl keine Reader-Mediennachweise erhält, bleiben `PHOTO`, `VIDEO` und `CAPTURE_MODE` auf `unknown`; sie werden niemals aus Konto oder Kameramodell abgeleitet. Ergänze einen der Befehle um `--toml`, um private `[[cameras]]`-Blöcke mit `enabled = false` zu erhalten. Beide `media_mode`-Werte sind auskommentierte Vorschläge; es wird kein aktiver Modus geschrieben. Aktiviere höchstens einen als Verarbeitungswunsch oder lasse das Feld für den fälligen Alt-Workflow weg. Prüfe vor dem Aktivieren UID, Alias, Kamerazeitzone und Routen mit Platzhaltern sowie die [Matrix ausführbarer Pfade](CONFIGURATION.md#automatischer-medienmodus). Nutzungshinweise und Diagnosen bleiben auf `stderr`; stdout bleibt direkt parsbares TOML. Halte die gesamte Ausgabe einschließlich der erzeugten TOML-Blöcke privat.

### Optionale read-only-Kameraprüfung

Ergänze einen der Befehle um `--check-modes`, um jede aufgelistete Kamera freiwillig prüfen zu lassen. **Dabei können Kameras aufwachen und Batterie sowie Mobilfunkdaten verbrauchen.** Stoppe vorher jeden laufenden Worker und schließe die passende Provider-App; es gilt strikt ein aktiver Client pro Konto. Der Befehl hat keine Worker-Datenbank und kann weder Worker-Zustand noch persistierte Sperren prüfen oder zurücksetzen — stoppe den Worker selbst. Eine Warnung mit diesen Hinweisen erscheint auf `stderr` vor dem ersten Kamera-Zugriff.

```bash
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ucon --check-modes \
    --secrets-file "$INSTALL/config/.env"
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ubox --check-modes --toml \
    --secrets-file "$INSTALL/config/.env"
```

Die Prüfung ist rein lesend und seriell: höchstens eine begrenzte Relay-Sitzung pro Kamera und Aufruf, mindestens 30 Sekunden Pause zwischen Sitzungsversuchen, ein enges SD-Inventarfenster (die letzte Stunde plus 60 Sekunden Toleranz) und ein Gesamtbudget von 30 Minuten, das als absolute monotone Frist durchgesetzt wird. Eine Sitzung beginnt nur, wenn eine konservative Obergrenze von 120 Sekunden pro Sitzung (einschließlich Cleanup) noch in das verbleibende Budget passt; diese Grenze wird nach der Relay-Suche vor dem Kamera-Wake erneut geprüft. Kameras, die nicht mehr konservativ in das Restbudget passen, werden als nicht geprüft gemeldet; bereits erreichte Ergebnisse bleiben erhalten. Gelesen werden der aktuelle Aufnahmemodus aus der Access-Antwort der Sitzung und die begrenzten Inventar-Metadaten; es werden niemals Einstellungen geändert, Medien angefordert oder heruntergeladen, Videos dekodiert, E-Mails versendet oder Warteschlange, Cursor und Fortschritt geschrieben. Das Sitzungsprotokoll tauscht beim Öffnen unvermeidlich einige Daten aus; ein Null-Datenverbrauch wird nicht versprochen. Bei DL04-Kameras ist der lokale Socket danach nachweislich geschlossen, die entfernte Freigabe bleibt jedoch unbestätigt (bekannte Protokollgrenze, als Hinweis auf `stderr`).

Die Spalten halten vier Fakten auseinander. `PHOTO` und `VIDEO` (`yes`, `no`, `unknown`) beschreiben unabhängig validierte Fähigkeitsnachweise genau dieser Kamera; beide können gleichzeitig `yes` sein. In dieser Version erhält die Prüfung keine Mediennachweise, daher bleiben beide auf `unknown` — auch SD-Zeilen, Begleitbilder, leere Karten und Lesefehler beweisen weder eine Fähigkeit noch ihr Fehlen. `CAPTURE_MODE` (`photo`, `video`, `unknown`) ist eine frische, rein lesende Beobachtung der aktuellen Einstellung, die mit dem Sitzungsbeginn zeitstempelt und zum Ausgabezeitpunkt erneut auf Frische (900 Sekunden) geprüft wird; sie beschreibt eine Einstellung, keine Fähigkeit, und `--tz` formatiert nur Anzeigezeiten. Der Wert wird erst nach dem Listenversuch der Sitzung übernommen, sodass ein später Widerspruch während der Inventarabfrage weiterhin `unknown` ergibt; aus einer Sitzung mit Identitätsbruch wird keine Beobachtung übernommen. Eine Modusänderung löscht unabhängig bestätigte Fähigkeiten niemals.

Fehler werden pro Kamera isoliert: Erreichbare Ergebnisse erscheinen weiterhin, Diagnosen nutzen ausschließlich feste bereinigte Fehlerarten und laufende Nummern auf `stderr`, und ein technischer Teilfehler endet mit einem Status ungleich null, während Tabelle oder TOML verwertbar bleiben. Ein Bedienerabbruch (Strg+C) wird an Phasengrenzen, an der Sendegrenze der Reader vor der Inventaranfrage und unmittelbar vor der regulären Ausgabe beachtet; nach dem Cleanup gibt er keine regulären Ergebnisse aus und endet mit Code 130; der lokale Close-Status kann unbestätigt sein und wird nicht als erfolgreich zugesagt. Bei `--toml` bleibt stdout auch dann parsbar, Profile bleiben `enabled = false`, und beide `media_mode`-Optionen bleiben auskommentiert. Ein auskommentierter Vorschlag erscheint nur bei eindeutigen Fähigkeitsnachweisen und vorhandenem implementiertem Bridge-Pfad; Anbieter oder aktueller Modus allein wählen niemals einen Modus. Ohne `--check-modes` bleibt die Ermittlung exakt wie oben beschrieben passiv.

Für serverseitig nach dem Login zugewiesene Regionalportale (`svcloc.api_dn`) aktiviert die sitzungsgebundene Richtlinie für `ucon` und `ubox` neben den exakt verifizierten Standard-Hosts die dreistufigen UBIA-Portalsubdomains (`portal.ubianet.com`, `portal-*.ubianet.com`, `portal.ubiam.com`, `portal-*.ubiam.com`); andere Hosts bleiben gesperrt. Die Anmeldung nutzt weiterhin nur den festen Login-Origin des jeweiligen Anbieters, und jede regionale Anfrage bleibt an die unveränderlichen Authentifizierungsdaten dieser Anmeldung und die festen API-Endpunkte gebunden (Geräteliste für beide Anbieter, Cloud-Ereignisliste ausschließlich für `ucon`); jeder POST nutzt eine neue isolierte Verbindung zur geprüften IP mit TLS-/SNI-Bindung. Syntax-, Regel- und Sitzungsbindungsfehler werden vor der DNS-Auflösung verworfen; nicht öffentliche, gemischte oder fehlerhafte DNS-Antworten werden nach der Auflösung und vor Verbindung, regionaler Warnung und authentifiziertem POST abgelehnt. Es gibt keine Weiterleitungen, keine gemeinsame Client-Nutzung, kein Ausweichziel und keine Login-Umgehung.

Vor jedem regionalen POST einschließlich Refreshs erscheint die feste Warnung `WARNING provider=ubox category=unverified_regional_api_host verification=domain_only` auf `stderr`. Diese feste Warnung bedeutet eine Prüfung der Domainrichtlinie, keine unabhängige Live-Verifizierung des einzelnen Regionalhosts und kein Versprechen regionaler oder Hardware-Unterstützung. Sie erscheint niemals auf stdout; die `--toml`-Ausgabe bleibt daher sauber. Das optionale lokale Dienstprotokoll zeichnet nur diese feste Warnung auf, jedoch keine Ziele, Adressen, Zugangsdaten oder Sitzungsdaten.

Die auskommentierte zweite Route zeigt, wie du ein weiteres Postfach oder ein [Bildportal eines Drittanbieters](CONFIGURATION.md#bildportale-von-drittanbietern) einbindest. Ersetze den Beispielserver und die Adressen und trage das Passwort unter `SMTP_PORTAL_PASSWORD` in `config/.env` ein.

## Debian und Proxmox LXC

Verwende für den Dienst einen unprivilegierten Container mit systemd als PID 1 und darin ein normales Benutzerkonto. Prüfe `python3 --version` (ab 3.12) und installiere dazu passend `python3-venv`, `python3-pip` und für Ucon- und UBox-Clips `ffmpeg`. Damit eine Benutzer-Unit nach dem Abmelden weiterläuft und nach einem Neustart automatisch startet, kann die Administration für das Installationskonto `loginctl enable-linger "$SERVICE_USER"` ausführen. Die [früheren LXC-Tests](../development/LXC.md) dokumentieren den geprüften Aufbau.

Als Nächstes [Kameras und Routen einrichten](CONFIGURATION.md) und [den Dienst testen](OPERATIONS.md#testlauf-und-dauerbetrieb).
