English | [Deutsch](README.de.md)

# Trailcam SMTP Bridge

Send photos from Ucon and UBox (UBIA) trail cameras to SMTP mailboxes or third-party image portals. All four schema-5 provider/media combinations have representative live checks: Ucon `photo` and `video_jpeg` (DEATTI DL04; Ucon video also WOLFANG WT08), plus UBox `video_jpeg` (XEGA XG-23 and WT08) and `photo` (DL04). FFmpeg and Pillow convert PIR clips to JPEGs. The UBox photo check used an existing type-3 SD original; the tested UBox app offers no photo toggle and returned the DL04 to video mode when re-enrolled, while XG-23 and WT08 are video-only. [Media modes](docs/en/CONFIGURATION.md#automatic-media-mode) · [Live evidence](docs/development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29)

Give each camera named SMTP routes, such as a STARTTLS archive and a [single-image portal](docs/en/CONFIGURATION.md#third-party-image-portals). An optional footer identifies the camera on the emailed copy. A persistent SQLite schema-5 queue tracks retries and receipts across restarts. Health alerts, retention, backups, updates and software rollback support unattended operation.

## Legal & Non-Affiliation Notice

**Trailcam SMTP Bridge is an independent, unofficial open-source project.** It has no affiliation, partnership, sponsorship, endorsement or official relationship with Revierwelt or any other third-party portal, camera manufacturer, cloud provider or app provider, including UBIA, Ucon, UBox, DEATTI, XEGA and WOLFANG.

All brand, product and service names and trademarks belong to their respective owners. They appear solely to identify technical compatibility. The project bundles no third-party portal endpoints or credentials. Operators are solely responsible for configuring their target servers and complying with the terms of service and legal requirements applicable to each connected service.

## Quickstart

Use a non-root account on Linux x86-64 with Python 3.12+ (`venv` and `pip`). Automatic Ucon and UBox clip conversion also needs system `ffmpeg`.

1. Clone the source with `git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src` and run `cd trailcam-src`.
2. Follow the [local build and installation steps](docs/en/INSTALLATION.md#private-source-installation). Build the ZIP, run `install.sh` and verify the stopped installation with `inspect-fresh`.
3. Enter the matching account in `config/.env`. Use [`trailcam-smtp-bridge devices --provider ucon` or `--provider ubox`](docs/en/INSTALLATION.md#account-camera-discovery) to find camera UIDs privately. An optional [`--check-modes`](docs/en/INSTALLATION.md#optional-read-only-camera-inspection) flag inspects each camera read-only; it can wake cameras and consume battery and mobile data.
4. Set camera time zones and routes in `config/config.toml`, complete `config/.env` and [check both files offline](docs/en/CONFIGURATION.md#offline-preflight).
5. [Run one foreground poll](docs/en/OPERATIONS.md#foreground-and-continuous-runs), then enable downloads and delivery when ready. Review the [systemd unit](docs/en/OPERATIONS.md#systemd) before starting it.

## Documentation

| User documentation | [English](docs/en/) | [Deutsch](docs/de/) |
| --- | --- | --- |
| Install and find cameras | [Installation](docs/en/INSTALLATION.md) | [Installation](docs/de/INSTALLATION.md) |
| Configure cameras, mail and alerts | [Configuration](docs/en/CONFIGURATION.md) | [Konfiguration](docs/de/CONFIGURATION.md) |
| Run, maintain and troubleshoot | [Operations](docs/en/OPERATIONS.md) | [Betrieb](docs/de/OPERATIONS.md) |

| Developer and verification material (English only) | Guides |
| --- | --- |
| Design and packaging | [Development index](docs/development/README.md) · [Build and verification](deploy/README.md) · [Templates](config/README.md) |
| Checks and research | [Diagnostics](tools/README.md) · [Tests](tests/README.md) · [Archive](archive/README.md) |

## Scope and license

This experimental version needs a **fresh schema-5 queue**. Earlier production approval covers a [specific DL04 setup](docs/development/RELEASE_ROADMAP.md#dl04-schema-2-production-decision). Grouped mail still awaits live acceptance. Use verified TLS or STARTTLS. Plain SMTP exposes photos, metadata and any login credentials. Review the [release roadmap](docs/development/RELEASE_ROADMAP.md), [production readiness](docs/development/PRODUCTION_READINESS.md) and [test evidence](docs/development/TEST_EVIDENCE.md) before deployment.

[MIT License](LICENSE). The [`_p4p.py` codec](src/trailcam_smtp_bridge/camera/_p4p.py) retains its upstream MIT notice and disclaimer. `kcp==0.1.6` is a separate dependency. Build privately from source. The local ZIP contains no third-party wheels.
