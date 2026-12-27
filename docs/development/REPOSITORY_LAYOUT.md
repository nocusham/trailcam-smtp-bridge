# Repository layout

| Path | Purpose |
| --- | --- |
| [README.md](../../README.md), [README.de.md](../../README.de.md) | English and German quickstarts and documentation indexes. |
| `src/trailcam_smtp_bridge/` | Installable runtime namespace and console entry point `trailcam-smtp-bridge`. [Runtime architecture](ARCHITECTURE.md) |
| `tools/` | Checkout-only camera, cloud and SMTP diagnostics. [Tool entry points](../../tools/README.md) |
| `deploy/`, `install.sh`, `update.sh`, `uninstall.sh` | Build, package, offline maintenance and unit rendering. These commands use the matching source checkout. [Deployment](../../deploy/README.md) |
| `tests/` | Isolated unittest coverage for runtime, packaging, guards and maintenance. [Test entry points](../../tests/README.md) |
| `archive/` | Completed milestone probes, historical tests, and archived [XG-23 offline tests](../../archive/research/xg23/README.md) with preserved third-party notices. Excluded from runtime imports, packaging, and mandatory tests. [Archive index](../../archive/README.md) |
| `config/` | Public configuration and credentials templates. Local runtime configuration belongs in the installation or private checkout. [Reference](../en/CONFIGURATION.md) |
| [`docs/en/`](../en/) | [Installation](../en/INSTALLATION.md), [configuration](../en/CONFIGURATION.md) and [operations](../en/OPERATIONS.md) in English. |
| [`docs/de/`](../de/) | [Installation](../de/INSTALLATION.md), [Konfiguration](../de/CONFIGURATION.md) and [Betrieb](../de/OPERATIONS.md) in German. |
| `docs/development/` | Architecture, protocol research, planning, dependency review and historical test evidence. [Development index](README.md) |

## Entry points and package boundaries

`pyproject.toml` uses a `src` layout. The runtime package does not import checkout diagnostics, tests, deployment modules or `archive/`. Active checkout tools and tests also never import `archive/`. The installed `trailcam-smtp-bridge` entry point exposes the worker alongside the `devices` (`--provider ucon|ubox`), `history`, `resolve` and `video-jpeg` subcommands.

Issue #58 removed all ten root-level Python files (nine wrappers and the `_checkout.py` bootstrap). The root shell entry points remain `install.sh`, `update.sh` and `uninstall.sh`. From the checkout root, run `PYTHONPATH=src python -m trailcam_smtp_bridge.trailcam_service --help` for the worker or `python -m tools.probe --help` for the DL04 readiness probe. Tests and tools register `src/` themselves. The previous SDK commands and helpers are available only in the [historical checkout](https://github.com/nocusham/trailcam-smtp-bridge/tree/a60ed3386e98eb07239f3084b5e2825a57a34fbc).

The wheel ships the runtime, metadata, entry point and project license, and excludes `archive/`. The development ZIP adds public templates, selected deployment helpers, the reference requirements and an integrity manifest, also excluding `archive/`. The installation and maintenance scripts run from the matching trusted checkout. [Bundle contents and build workflow](../../deploy/README.md#development-bundle)

## Documentation ownership

Keep the English and German quickstarts and operator guides in sync. Write development documentation in English. German owner assignments and review reports can retain their language. Report captured evidence with its date, commit, platform and source. Keep an authoritative copy of status in the [roadmap](RELEASE_ROADMAP.md) and historical measurements in the [evidence index](TEST_EVIDENCE.md). Keep operational commands in the bilingual guides and historical commands alongside their original investigation.
