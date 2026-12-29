English | [Deutsch](../de/OPERATIONS.md)

# Operations

Use the installation owner and the matching source checkout. Keep one writer per queue and one client per provider account. Close the phone apps. Complete the [offline preflight](CONFIGURATION.md#offline-preflight) before the first network request from the worker.

## SQLite schema 4

Start with a **fresh queue** (`user_version = 4`). There is no in-place migration from schema 1, 2 or 3. Preserve the old installation, database, media and configuration together. Resolve uncertain mail with the matching program. Stop the old worker before using the accounts again. A new queue has no earlier receipts, so overlapping exports can duplicate mail.

## Foreground and continuous runs

Adjust `INSTALL` if needed. These Bash variables are used throughout this guide. The last line performs one real cloud poll for the enabled providers.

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

Omitting `--download`, `--send` and `--send-alerts` restricts external activity to cloud polling. The worker still creates the queue and lock, records events and telemetry and can prune telemetry history. Use `"$CLI" --help` for a local check.

Start continuous delivery only when you intend to access cameras and send mail. The following command enables all three actions. Stop it with Ctrl+C before starting a service.

```bash
"$CLI" --config "$CONFIG" --queue-db "$DB" --output-dir "$MEDIA" \
    --loop --interval 60 --download --send --send-alerts
```

- Choose `--cycles` (1–1,000, default 1) or `--loop`. The interval is 10–900 seconds, default 60. Slow cycles can take longer.
- `--download` allows camera reads. `--send` permits delivery of eligible images, including queued work, and [retention cleanup](CONFIGURATION.md#retention). `--cleanup` enables cleanup even without sending. `--send-alerts` also needs [enabled alerts](CONFIGURATION.md#health-alerts).
- Use `--resume-login ucon` or `--resume-login ubox` only after correcting a blocked account. The flag is repeatable and clears only the named provider's block and retry state. Other providers operate independently.

## Systemd

From the checkout, render **one** variant. The commands only print unit text. Set `SERVICE_USER` to the existing non-root installation owner for system mode.

```bash
python3 -m deploy.systemd_unit --directory "$INSTALL" --mode user
python3 -m deploy.systemd_unit --directory "$INSTALL" --mode system --user "$SERVICE_USER"
```

Both variants poll in a loop. Append the intended `--download`, `--send` and `--send-alerts` flags **when rendering**. For a user unit, save the reviewed output as `~/.config/systemd/user/trailcam-smtp-bridge.service`. An administrator can run `loginctl enable-linger "$SERVICE_USER"` to allow operation after logout and startup at boot.

```bash
systemctl --user daemon-reload
systemctl --user enable --now trailcam-smtp-bridge.service
systemctl --user status trailcam-smtp-bridge.service
journalctl --user -u trailcam-smtp-bridge.service -n 50
```

For the system variant have an administrator install the unit in `/etc/systemd/system/` and use the same commands without `--user`. **Before maintenance**, run `systemctl --user disable --now trailcam-smtp-bridge.service` (adjust for system mode), stop all other writers and prevent restarts. Re-enable only after verification.

Generated units require `install-info.json`. Negative `ConditionPathExists=` checks use the absolute paths to `.maintenance-in-progress` and `.maintenance-in-progress.pending`. If either exists, follow [interrupted maintenance recovery](#interrupted-maintenance) before starting.

## Delivery and retry

### DL04 downloads

Automatic intake waits for the cloud cursor to pass the capture second plus four seconds before a read. After download, a successful poll must advance beyond the saved attempt time. A single cycle can leave a verified original waiting. Continue polling the same queue. Ambiguous events or incomplete SD listings block delivery. Preserve the receipts and original for review. A preview never substitutes for a verified original.

### Automatic UBox clips

With [PIR video configured](CONFIGURATION.md#ubox-pir-clips), pending activity survives restarts and failures. When a route is available, each eligible cycle can fetch the oldest pending clip. Sessions are at least 30 seconds apart. The SD scan overlaps the previous scan by up to 15 minutes, bounded by intake start and retention, and ends 60 seconds beyond the cycle time. Activity hints cannot guarantee complete coverage.

A derived JPEG can go out in the same cycle. Automatic SMTP retries use the stored base JPEG without another camera session. After the last clip or an empty scan, the worker tries to refresh the activity baseline.

### Automatic UBox original photos

With [`media_mode = "photo"`](CONFIGURATION.md#ubox-original-photos), the same passive hint and bounded session fetch a verified type-3 SD original instead of a clip. The trigger, 30-second session gap, restart durability and per-second deduplication match the clip path; at most one original is stored per camera and cycle. The path is offline-verified but not live-verified on the reference devices, and it can wake the camera and consume battery and mobile data.

Photo and video due-ness are tracked independently: switching `media_mode` no longer consumes or wakes the other mode's open work. Open photo seconds remain due when returning to photo mode without new movement, and an open clip series never wakes photo mode. If a scan finds an empty inventory, a bounded recheck (anchored to the current genuine hint, at most 180 seconds) catches delayed SD visibility without looping. Activity between listing and close survives restart and a failed refresh; applying the same hint twice neither erases nor duplicates work. The completing camera's refresh hint is evaluated only after completion, with telemetry and other cameras unchanged. An identical hint after proven processing causes no additional session; a newer media timestamp does not cover an older unprocessed hint. A permanently invalid candidate is skipped after three recorded attempts so the next eligible second is processed. A transient photo failure retries only in photo mode and does not wake video or unset mode, while legacy video transport retries remain due. Only a fully validated, stored original confirms photo capability; an empty scan, a companion JPEG or a failed transfer confirms nothing.

### SMTP receipts

Due alerts take priority. Image delivery rotates through eligible camera and route pairs, with at most one attempt per destination per round. Each route retains its own receipts and retry timing. A definite setup failure delays the route for five minutes, doubling up to an hour. A smaller server `SIZE` can split groups and be remembered for up to 24 hours.

SMTP acceptance confirms server handoff. Check the inbox or portal separately. An ambiguous outcome or failed acceptance commit leaves the entire message `uncertain`, blocking that camera's mailbox across route aliases. Other destinations remain eligible. [Inspect the Message-ID](#uncertain-deliveries) before retrying.

## Manual commands

Stop the worker first. Keep command output, exports, filenames and identifiers private. Each subcommand supports `--help`.

### Camera discovery

Use [`devices --provider ucon` or `devices --provider ubox`](INSTALLATION.md#account-camera-discovery) for cloud-only discovery. `--toml` prints disabled profiles. The optional [`--check-modes`](INSTALLATION.md#optional-read-only-camera-inspection) flag additionally inspects each camera read-only over one bounded serial session; it can wake cameras and consume battery and mobile data, so stop the worker and close the provider app first. Reachable results survive per-camera failures, a technical partial failure exits non-zero with a sanitized `stderr` summary, and `--toml` stdout stays parseable. Sessions only start while a conservative 120-second per-session bound fits into the remaining 30-minute deadline; an operator interrupt is honored at phase boundaries, at the reader's send boundary before the inventory request and immediately before the regular output, exits 130 after cleanup and outputs no regular results. Keep all output private.

### Historical delivery

`history` is **Ucon-only**. Set `CAMERA` to the configured alias and `FIRST` and `LAST` to inclusive dates in `YYYY-MM-DD` format. Even a preview can contact Ucon.

```bash
"$CLI" history --config "$CONFIG" --queue-db "$DB" --camera "$CAMERA" \
    --from "$FIRST" --to "$LAST" --tz Europe/Berlin
```

Add `--download --output-dir "$EXPORT_PARENT"` for a new private export and manifest. Verified local copies can be reused. Missing files may wake the camera. Use `--batch-limit` to bound remote reads. A failure may leave a partial export.

Add `--send` to the download request for all enabled routes or include `--route "$ROUTE"` to select one. The sender checks its own fresh cloud query, the complete export and each destination before submission. `--resend` permits known repeats, `--allow-unknown-history` permits missing delivery history. Both risk duplicates. Neither overrides uncertain receipts.

### Uncertain deliveries

Inspect automatic and historical outcomes offline for either provider, including disabled cameras.

```bash
"$CLI" resolve --config "$CONFIG" --queue-db "$DB" --camera "$CAMERA"
```

Filter with `--kind automatic` or `--kind historical` and optionally `--route "$ROUTE"`. Only with positive evidence for the entire message, add `--message-id "$MESSAGE_ID"` and `--decision accepted` or `--decision not-submitted`. Confirm exactly at the terminal and supply a non-secret evidence reference for automatic mail. A missing inbox message does not prove that the server rejected it. A confirmed non-submission can reopen eligible automatic work. Resolution itself sends no mail.

### Manual video conversion

Set `CLIP` to a private regular MP4 and `JPEG` to a new file. For a standalone offline render use `"$CLI" video-jpeg --clip "$CLIP" --output "$JPEG" --max-panels 2`.

For queue delivery with either provider, set `CAPTURE_UTC` to the capture time in Unix seconds. This example **writes to the queue** and checks the MIME plan without sending. Keep the input clip unchanged through delivery. A later worker with `--send` can dispatch it.

```bash
"$CLI" video-jpeg --clip "$CLIP" --config "$CONFIG" --queue-db "$DB" \
    --output-dir "$MEDIA" --camera "$CAMERA" --capture-utc "$CAPTURE_UTC"
```

Add `--send` for immediate submission and optionally `--route "$ROUTE"` to select a destination. See [video settings](CONFIGURATION.md#video-derived-jpegs).

## Logs and local state

The unit logs to journald. To mirror foreground output use `--log-file "$INSTALL/logs/service.log" --log-level INFO`. `DEBUG` requires that filename in a private `0700` directory. [File rotation](CONFIGURATION.md#retries-and-logging) is independent of journal retention.

After storage interruption, stop writers and preserve the current files. Preview reconciliation with `"$INSTALL/.venv/bin/python" -m trailcam_smtp_bridge.media_retention --config "$CONFIG" --queue-db "$DB" --output-dir "$MEDIA" --reconcile-originals`. Review before adding `--apply`. Only eligible unsent events can return to pending. Existing bytes and prior receipts are preserved.

## Backups and restore rehearsal

Run maintenance from the trusted checkout with an external Python interpreter. Stop all writers. An installed state backup requires an initialized schema-4 queue and its lock. For a completed, unused installation run `python3 -m deploy.program_backup inspect-fresh --directory "$INSTALL"` instead.

Treat all backups as secrets. Use fresh destinations under a private parent outside the installation. Keep a verified copy on separate storage. This example creates and checks both backups and rehearses a full restore.

```bash
SAVE="$(mktemp -d "$HOME/trailcam-backup.XXXXXXXX")"
python3 -m deploy.state_backup create-installation --directory "$INSTALL" --destination "$SAVE/state"
python3 -m deploy.state_backup verify --backup "$SAVE/state"
python3 -m deploy.state_backup rehearse --backup "$SAVE/state" --destination "$SAVE/rehearsal"
python3 -m deploy.program_backup save --directory "$INSTALL" --destination "$SAVE/program"
python3 -m deploy.program_backup verify --backup "$SAVE/program"
```

- State covers configuration, credentials, SQLite and managed media. Program backup covers the exact ZIP and installation metadata. Save external exports separately. Neither includes logs or the virtual environment.
- `--without-media` on creation still validates referenced source files. Verify a partial backup with `--allow-without-media`. It cannot restore images or support a full rehearsal.
- A rehearsal copies only media and `events.sqlite3.inert`. Original absolute references remain. It never activates or overwrites an installation. Nested mounts, including bind mounts, are refused in managed media. Resolve uncertain historical sends and interrupted cleanup before backup.

## Updates and rollback

Use a different reviewed schema-4 commit. Stop all writers, verify a backup and run [configuration preflight](CONFIGURATION.md#offline-preflight) from the candidate checkout. Rebuilds can need package downloads. Run each step separately and stop on failure.

**Before updating older routes**, replace every `password` entry in TOML with a `password_env` reference and move the value to `config/.env`. Check disabled examples too. Keep existing route names and recipients for pending deliveries. Older versions reject the new `allow_insecure_auth` key, so check compatibility before rollback. Versions without configurable mail language also reject the top-level `mail_language` key as unknown: remove that key from the retained configuration **before rolling back to such a version**. Current versions default to German when it is absent; restore the desired key after upgrading again. Existing delivery evidence remains retained.

1. **Prepare** a fresh `backups/update-NAME` group. This stages the candidate and backs up the old program and state. Never start the staged copy.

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

2. **Apply** with `bash update.sh --apply --directory "$INSTALL" --prepared "$GROUP"`. This takes another state snapshot under lock, rechecks compatibility and rebuilds the program at its final path.
3. **Roll back only if needed.** Set `NEW_GROUP` to an unused `$INSTALL/backups/update-NAME`. Run `bash update.sh --rollback --directory "$INSTALL" --source "$GROUP" --destination "$NEW_GROUP"` using the currently applied group. This restores the previous compatible program while retaining current configuration, SQLite, media and receipts. Replacing the queue with an older copy risks duplicate mail.

Preparation and rollback accept `--without-media` for explicitly partial backups. After apply or rollback, rotation keeps the current group plus the two most recent other verified groups. Manual, incomplete or altered groups remain. Check the result before restarting.

### Interrupted maintenance

If `.maintenance-in-progress` or its `.pending` file remains, **keep the worker stopped**. Identify the interrupted group from the marker and update records. For an interrupted rollback use its new destination group. With `GROUP` set to that group, run `bash update.sh --recover --directory "$INSTALL" --prepared "$GROUP"` from outside the installation. Recovery verifies the previous program, current database and media before clearing the interlock. Never remove the marker by hand. Preserve the group and keep the installation inactive if recovery fails.

## Uninstall

Disable the unit, stop all writers and verify an external backup. Run from outside the installation. Remove external unit files separately.

| Intent | Command |
| --- | --- |
| Preview | `bash uninstall.sh --directory "$INSTALL"`. Add `--purge` to preview complete removal. |
| Remove the environment and retain private data, backups and artifacts | `bash uninstall.sh --directory "$INSTALL" --execute` |
| Permanently delete the entire installation including credentials and internal backups | `bash uninstall.sh --directory "$INSTALL" --purge --execute --confirm-directory "$INSTALL"` |

Purge requires the exact canonical absolute path and no embedded mounts. It can follow a keep-data uninstall. Preserve any interrupted quarantine for inspection.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| Login remains blocked after restart (`20005`) | Correct the account, stop other clients and add `--resume-login ucon` or `--resume-login ubox` to one foreground poll. |
| Credentials missing | Check `TRAILCAM_SECRETS_FILE`, ownership and permissions. Regenerate old units and repeat the [offline check](CONFIGURATION.md#offline-preflight). |
| UBox `video_decode` | Check `ffmpeg -version` and HEVC support under the service account. Pending work retries with backoff. |
| Extra UBox scan with `downloaded=0` | A 4G sleep update can arrive 80–110 s after logout. Check [PIR mode](CONFIGURATION.md#ubox-pir-clips). Disable unsupported 24/7 recording. |
| Portal misses images or mixes cameras | Check the recipient and use `mode = "single"`. For a shared address, enable the [image footer](CONFIGURATION.md#image-footer). |
| TLS failure or unencrypted SMTP warning | Check the server, port and certificate. The warning lists only `<camera>/<route>` and flags unencrypted logins. Review the [third-party image portal settings](CONFIGURATION.md#third-party-image-portals) before enabling plain SMTP. |
| `smtp_oversize` | Compare serialized MIME size with `max_message_bytes` and server `SIZE`. Video quality already steps down to the configured minimum. Preserve the held file and receipt. Later images can proceed. |
| Startup blocked by maintenance | Keep writers stopped and use [verified recovery](#interrupted-maintenance) with the matching group. |
