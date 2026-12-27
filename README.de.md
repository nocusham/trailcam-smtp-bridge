[English](README.md) | Deutsch

# Trailcam SMTP Bridge

Die SMTP-Bridge läuft auf deinem eigenen Linux-System und schickt Bilder von Ucon- und UBox-Wildkameras (UBIA) an deine Postfächer oder an Revierwelt. Bei **Ucon** prüft sie die Originalfotos von der SD-Karte (Referenzmodell DEATTI DL04). Aus **PIR-Videos von UBox** erzeugt sie mit FFmpeg und Pillow JPEGs (getestet mit XEGA XG-23 und WOLFANG WT08).

Richte pro Kamera benannte SMTP-Routen ein, etwa für ein Archiv mit STARTTLS und ein eigenes oder gemeinsam genutztes Revierwelt-Gerät. Eine optionale Fußzeile kennzeichnet die Kamera auf der versendeten Kopie. Die SQLite-Warteschlange mit Schema 4 speichert Wiederholungsversuche und Versandbelege über Neustarts hinweg. Für den Dauerbetrieb stehen Warnmeldungen, automatische Bereinigung, Sicherungen, Updates und die Rückkehr zur vorherigen Programmversion bereit.

## Schnellstart

Du brauchst Linux x86-64, ein Konto ohne Root-Rechte und Python 3.12 oder neuer mit `venv` und `pip`. Für die automatische Verarbeitung von UBox-Videos muss `ffmpeg` auf dem System installiert sein.

1. Klone das Repository mit `git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src` und wechsle mit `cd trailcam-src` ins Quellverzeichnis.
2. Folge der [Installationsanleitung](docs/de/INSTALLATION.md#private-installation-aus-dem-quellcode). Erstelle das ZIP lokal, führe `install.sh` aus und prüfe die noch unbenutzte Installation mit `inspect-fresh`.
3. Trage das jeweilige Konto in `config/.env` ein. Ermittle die Kamera-UIDs mit [`trailcam-smtp-bridge devices --provider ucon` oder `--provider ubox`](docs/de/INSTALLATION.md#kameras-und-uids-ermitteln). Halte die Ausgabe privat.
4. Stelle Kamerazeitzonen und Routen in `config/config.toml` ein, ergänze `config/.env` und [prüfe beide Dateien offline](docs/de/CONFIGURATION.md#konfiguration-offline-prüfen).
5. [Teste zunächst eine Cloud-Abfrage im Vordergrund](docs/de/OPERATIONS.md#testlauf-und-dauerbetrieb). Schalte danach gezielt Download und Versand frei. Prüfe die [systemd-Unit](docs/de/OPERATIONS.md#systemd) vor dem Start.

## Dokumentation

| Anleitungen für den Betrieb | [English](docs/en/) | [Deutsch](docs/de/) |
| --- | --- | --- |
| Installieren und Kameras finden | [Installation](docs/en/INSTALLATION.md) | [Installation](docs/de/INSTALLATION.md) |
| Kameras, Versand und Warnungen einrichten | [Configuration](docs/en/CONFIGURATION.md) | [Konfiguration](docs/de/CONFIGURATION.md) |
| Dienst betreiben, warten und Fehler beheben | [Operations](docs/en/OPERATIONS.md) | [Betrieb](docs/de/OPERATIONS.md) |

| Entwicklung und Prüfung (nur Englisch) | Dokumente |
| --- | --- |
| Aufbau und Paketierung | [Entwicklungsübersicht](docs/development/README.md) · [Paketbau und Prüfung](deploy/README.md) · [Vorlagen](config/README.md) |
| Tests und Forschung | [Diagnose](tools/README.md) · [Tests](tests/README.md) · [Archiv](archive/README.md) |

## Einsatzbereich und Lizenz

Diese experimentelle Version braucht eine **neue Warteschlange mit Schema 4**. Die bisherige Freigabe für den Produktivbetrieb gilt für eine [bestimmte DL04-Konfiguration](docs/development/RELEASE_ROADMAP.md#dl04-schema-2-production-decision). Der Praxistest für den gebündelten Versand steht noch aus. Über Port 5025 gelangen Fotos und Metadaten **unverschlüsselt** zu Revierwelt. Prüfe vor dem Einsatz die [Roadmap](docs/development/RELEASE_ROADMAP.md), den [Freigabestand](docs/development/PRODUCTION_READINESS.md) und die [Testergebnisse](docs/development/TEST_EVIDENCE.md).

[MIT-Lizenz](LICENSE). Der [Codec `_p4p.py`](src/trailcam_smtp_bridge/camera/_p4p.py) behält den ursprünglichen MIT-Lizenzhinweis und Haftungsausschluss. `kcp==0.1.6` ist eine separate Abhängigkeit. Erstelle das ZIP privat aus dem Quellcode. Es enthält keine Wheels von Drittanbietern.
