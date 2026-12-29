# Build and verification contract

| Operator task | English | Deutsch |
| --- | --- | --- |
| Build privately, install and discover cameras | [Installation](../docs/en/INSTALLATION.md) | [Installation](../docs/de/INSTALLATION.md) |
| Run the service, back up, update, roll back, recover or uninstall | [Operations](../docs/en/OPERATIONS.md) | [Betrieb](../docs/de/OPERATIONS.md) |

## Installation contract

Use a trusted checkout on Linux x86-64, Python 3.12+ with `venv` and `pip` and an unprivileged owner. Keep the maintenance interpreter outside the installation. [`install.sh`](../install.sh) requires the full lowercase commit ID, trusted outer SHA-256 and matching ZIP. It refuses existing targets and symlinks, builds the environment at its final path, installs pinned dependencies and retains the exact ZIP. Completion leaves a stopped installation with private templates. [`inspect-fresh`](program_backup.py) checks the marker, bundle and unused state before first start.

## Development bundle

[`build-local.sh`](build-local.sh) exports committed `HEAD`, sets `SOURCE_DATE_EPOCH` from the commit time and builds in a temporary environment. Supply an absolute Python path and an unused absolute `.zip` path in a private directory. Only the digest goes to stdout.

```bash
SHA256="$(bash deploy/build-local.sh "$REF_PY" "$BUNDLE")"
python3 -m deploy.release_bundle verify --bundle "$BUNDLE" --commit "$(git rev-parse HEAD)"
```

[`check_wheel.py`](check_wheel.py) checks the project wheel against the source export. [`release_bundle.py`](release_bundle.py) defines the exact 12-file payload.

- One `trailcam_smtp_bridge` wheel in `dist/`, `LICENSE`, [`CHANGELOG.md`](../CHANGELOG.md) and [`RELEASE_README.md`](RELEASE_README.md) as `README.md`.
- Both [public templates](../config/README.md), `deploy/__init__.py`, the configuration and schema guards, the state backup helper, [build pins](requirements-build.txt) and [runtime pins](requirements-reference.txt).

The additional `manifest.json` records format `1`, status `development-only`, `source_commit` and each payload member's size and SHA-256. Verification rejects missing, extra, duplicate, encrypted, oversized or non-regular entries and checks file modes and digests. The ZIP excludes third-party wheels, checkout scripts, archives and private state. A manifest verifies consistency. Trust the source and obtain the outer digest from the reviewed build or an independent trusted channel. Version pins do not provide a hash-locked offline distribution.

## Offline verification gates

Start at the root of a clean checkout with full history. The scripts use disposable environments and synthetic peers. Package downloads can require network access. No live camera, provider or mail account is needed. Install system `ffmpeg` for the video cases.

```bash
REF_PY="$(command -v python3)"
bash deploy/check-package.sh "$REF_PY"
bash deploy/check-install.sh "$REF_PY"
bash deploy/check-update.sh "$REF_PY"
```

| Gate | Checks |
| --- | --- |
| [Package](check-package.sh) | Exact pins, dependency consistency, wheel and ZIP, installed imports and CLI outside the checkout, `SDK_ABSENT=OK` and full active regression suite. |
| [Install](check-install.sh) | Local build, digest and permission checks, overwrite refusal, installed configuration, logging, unit rendering, program backup and synthetic worker, mail, restart and history. |
| [Update](check-update.sh) | First schema-5 commit to `HEAD` by default. Rejects the schema-4 fixture before activation and verifies the applied program, current receipts and media. See [additional lifecycle modes](../tests/README.md#installation-and-maintenance). |

**Interim rule for [#74](https://github.com/nocusham/trailcam-smtp-bridge/issues/74).** While `GHSA-rr9w-vmjp-9cg9` applies to pinned `Pillow==13.0.0`, run the package gate **without the optional second OSV report argument**. Passing this gate provides no advisory clearance.

For a separate [dependency review](../docs/development/DEPENDENCY_REVIEW.md), a fresh absolute report path selects commit-bound evidence mode. It reinstalls build tools, records the bundle, platform and artifact hashes, resolves capture dependencies separately and queries OSV. Review `packages`, `native.isolated_inputs` (version evidence only) and `capture_inputs`. Findings fail the gate after report creation. Incomplete builds or queries can fail earlier.

## Schema 5 compatibility

UBox clips and type-3 originals share passive SD intake. Representative live checks covered both paths on schema 5; the DL04 original-photo check and its UBox app mode limit are recorded in the [live evidence](../docs/development/TEST_EVIDENCE.md#schema-5-cross-provider-live-verification-85-2026-12-29). The XG-23 and WT08 reference cameras support video only.

[`config_compatibility.py`](config_compatibility.py) uses the candidate parsers with an explicit secrets file and no inherited credential fallback. It checks enabled provider credentials, routes and alert settings. [`schema_compatibility.py`](schema_compatibility.py) requires `user_version = 5`, `application_id = 0` and the exact reviewed SQLite catalog, including constraints and indexes. Older queues require [separate installations](../docs/en/OPERATIONS.md#sqlite-schema-5).

[State backups](state_backup.py) check foreign keys, canonical camera keys, `sd_intake` state for canonical Ucon and UBox keys, plans, recipient bindings, receipts and the deletion journal. Both backup modes verify source media under the queue lock. An unresolved historical send blocks verification because its export is external. Preparation, apply and rollback check compatibility and saved mailbox bindings against snapshots before exchanging program paths. Software rollback retains current state.

## Interrupted maintenance and recovery

[Unit rendering](systemd_unit.py) sets absolute paths, `TRAILCAM_SECRETS_FILE`, `UMask=0077`, `NoNewPrivileges=true`, journal output, a 60-second failure restart, SIGINT and a 90-second stop timeout. Both unit types require `install-info.json` and reject either maintenance marker. Regenerate older units before a guarded exchange.

[Apply](update_apply.py) and [rollback](rollback.py) use the [interlock](maintenance.py) outside exchanged paths. The pending file is flushed and renamed to `.maintenance-in-progress` before the exchange. The [worker guard](../src/trailcam_smtp_bridge/maintenance_guard.py) checks both names before opening the queue and again under lock. [Recovery](recover.py) validates the interrupted group, previous bundle, current SQLite and media, and reinstated runtime before clearing the markers. Keep a failed installation inactive. [Recovery procedure](../docs/en/OPERATIONS.md#interrupted-maintenance) · [Release decisions](../docs/development/RELEASE_ROADMAP.md)
