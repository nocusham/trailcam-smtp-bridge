# Development documentation

For setup and operation, start with [README.md](../../README.md) or [README.de.md](../../README.de.md). The matching installation, configuration and operations guides live in [docs/en/](../en/) and [docs/de/](../de/). The [build and verification contract](../../deploy/README.md) complements the English development material in `docs/development/`.

Use the [repository layout](REPOSITORY_LAYOUT.md) to find the code and the [runtime architecture](ARCHITECTURE.md) to follow an event through delivery. The [test guide](../../tests/README.md) covers offline checks.

## Design and release decisions

- [Internal camera library](INTERNAL_CAMERA_LIBRARY.md), [UBox protocol research](UBOX_RESEARCH.md) and [UBox and Ucon app analysis](UBOX_UCON_APP_ANALYSIS.md)
- [Optional device inspection](DEVICE_INSPECTION.md) — sources, session bounds and limits of `devices --check-modes`
- [Offline SD photo selection](SD_PHOTO_SELECTION.md) — complete-inventory rules, schema-4 evidence and deduplication limits
- [Release roadmap](RELEASE_ROADMAP.md), [production readiness](PRODUCTION_READINESS.md) and [dependency review](DEPENDENCY_REVIEW.md)

## Historical evidence

Use the [verification evidence](TEST_EVIDENCE.md) to check which commits, devices and environments were tested. Historical commands may refer to [archived tools](../../archive/README.md).

- **Deployment and mail** — [Debian LXC checks](LXC.md), [S5.6 DL04 cloud polling](S56_DL04_UBIA.md) and [Revierwelt SMTP import](REVIERWELT_PORT_5465_TEST_REPORT.md)
- **DL04 readback** — [Read-only session](DL04_READ_SESSION.md), [SD inventory](DL04_SD_INVENTORY.md), [original comparison](DL04_ORIGINAL.md), [measurements](DL04_MEASUREMENTS.md) and [repeatability](DL04_SERIES.md)
- **DL04 delivery** — [Service download](DL04_SERVICE.md), [acceptance plan](DL04_STEP_9.md) and [trial tools](DL04_TRIAL.md)
- **XG-23 and UBox** — [Initial evidence](XG23_UBOX_EVIDENCE.md), [compatibility review](XG23_UBOX_COMPATIBILITY.md) and [follow-up tests](XG23_UBOX_FOLLOWUP.md)
- **SD photo selection and UBox originals** — [Offline selection and evidence](SD_PHOTO_SELECTION.md) and [UBox original photos and passive intake (#85.6b)](UBOX_ORIGINAL_PHOTOS.md)
- **Project history** — [Development history](DEVELOPMENT_HISTORY.md) and [Phase A audit brief in German](PHASE_A_AUDIT_PROMPT.md)
