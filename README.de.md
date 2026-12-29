[English](README.md) | Deutsch

# Trailcam SMTP Bridge

Die SMTP-Bridge läuft auf deinem eigenen Linux-System und schickt Bilder von Ucon- und UBox-Wildkameras (UBIA) an SMTP-Postfächer oder Bildportale von Drittanbietern. Für alle vier Provider-/Medien-Kombinationen mit Schema 5 liegen repräsentative Live-Prüfungen vor: Ucon `photo` und `video_jpeg` (DEATTI DL04, Ucon-Video zusätzlich WOLFANG WT08) sowie UBox `video_jpeg` (XEGA XG-23 und WT08) und `photo` (DL04). FFmpeg und Pillow erzeugen aus PIR-Clips JPEGs. Die UBox-Fotoprüfung verwendete ein vorhandenes Typ-3-SD-Original; die getestete UBox-App bietet keinen Foto-Umschalter und setzte die DL04 beim erneuten Einbinden auf Videomodus zurück, während XG-23 und WT08 reine Videokameras sind. [Medienmodi](docs/de/CONFIGURATION.md#automatischer-medienmodus) · [Live-Nachweise](docs/development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29)

Richte pro Kamera benannte SMTP-Routen ein, etwa für ein Archiv mit STARTTLS und ein [Bildportal für Einzelbilder](docs/de/CONFIGURATION.md#bildportale-von-drittanbietern). Eine optionale Fußzeile kennzeichnet die Kamera auf der versendeten Kopie. Die SQLite-Warteschlange mit Schema 5 speichert Wiederholungsversuche und Versandbelege über Neustarts hinweg. Für den Dauerbetrieb stehen Warnmeldungen, automatische Bereinigung, Sicherungen, Updates und die Rückkehr zur vorherigen Programmversion bereit.

## Rechtlicher Hinweis und Abgrenzung

**Trailcam SMTP Bridge ist ein unabhängiges, inoffizielles Open-Source-Projekt.** Es steht in keiner offiziellen Beziehung zu Revierwelt oder anderen Drittportalen, Kameraherstellern, Cloud- oder App-Anbietern wie UBIA, Ucon, UBox, DEATTI, XEGA und WOLFANG. Es besteht weder eine Zugehörigkeit noch eine Partnerschaft mit diesen Anbietern. Sie sponsern das Projekt nicht und sprechen keine offizielle Empfehlung dafür aus.

Alle Marken-, Produkt- und Dienstnamen sowie Warenzeichen gehören ihren jeweiligen Inhabern. Sie dienen ausschließlich der sachlichen Angabe technischer Kompatibilität. Das Projekt liefert keine Serveradressen oder Zugangsdaten für Drittportale mit. Wer die Bridge betreibt, ist allein dafür verantwortlich, die eigenen Zielserver einzurichten und die geltenden Nutzungsbedingungen und gesetzlichen Vorgaben für jeden angebundenen Dienst einzuhalten.

## Schnellstart

Du brauchst Linux x86-64, ein Konto ohne Root-Rechte und Python 3.12 oder neuer mit `venv` und `pip`. Für die automatische Verarbeitung von Ucon- und UBox-Videos muss `ffmpeg` auf dem System installiert sein.

1. Klone das Repository mit `git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src` und wechsle mit `cd trailcam-src` ins Quellverzeichnis.
2. Folge der [Installationsanleitung](docs/de/INSTALLATION.md#private-installation-aus-dem-quellcode). Erstelle das ZIP lokal, führe `install.sh` aus und prüfe die noch unbenutzte Installation mit `inspect-fresh`.
3. Trage das jeweilige Konto in `config/.env` ein. Ermittle die Kamera-UIDs mit [`trailcam-smtp-bridge devices --provider ucon` oder `--provider ubox`](docs/de/INSTALLATION.md#kameras-und-uids-ermitteln). Halte die Ausgabe privat. Das optionale [`--check-modes`](docs/de/INSTALLATION.md#optionale-read-only-kameraprüfung) prüft jede Kamera rein lesend; dabei können Kameras aufwachen und Batterie sowie Mobilfunkdaten verbrauchen.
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

Diese experimentelle Version braucht eine **neue Warteschlange mit Schema 5**. Die bisherige Freigabe für den Produktivbetrieb gilt für eine [bestimmte DL04-Konfiguration](docs/development/RELEASE_ROADMAP.md#dl04-schema-2-production-decision). Der Praxistest für den gebündelten Versand steht noch aus. Nutze TLS oder STARTTLS mit Zertifikatsprüfung. Bei unverschlüsseltem SMTP sind Fotos, Metadaten und etwaige Zugangsdaten mitlesbar. Prüfe vor dem Einsatz die [Roadmap](docs/development/RELEASE_ROADMAP.md), den [Freigabestand](docs/development/PRODUCTION_READINESS.md) und die [Testergebnisse](docs/development/TEST_EVIDENCE.md).

[MIT-Lizenz](LICENSE). Der [Codec `_p4p.py`](src/trailcam_smtp_bridge/camera/_p4p.py) behält den ursprünglichen MIT-Lizenzhinweis und Haftungsausschluss. `kcp==0.1.6` ist eine separate Abhängigkeit. Erstelle das ZIP privat aus dem Quellcode. Es enthält keine Wheels von Drittanbietern.
