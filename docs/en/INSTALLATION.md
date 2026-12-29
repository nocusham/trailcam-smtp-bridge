English | [Deutsch](../de/INSTALLATION.md)

# Installation

## Requirements

Use Linux x86-64 and an unprivileged account that will own the installation and run the worker. Install Python 3.12+ with `venv` and `pip`, IANA time zone data, Bash, Git, `tar` and `sha256sum`. A C compiler and matching Python development headers are needed only if `kcp` has no compatible wheel. Building and installing can download packages.

For automatic Ucon and UBox clips, put system `ffmpeg` with the appropriate decoder (HEVC for the tested cameras) on the service's `PATH`. Check with `ffmpeg -version` under the service account.

## Private source installation

The [source-only model (option 1)](../development/RELEASE_ROADMAP.md#private-dl04-source-builds) provides no public release ZIPs or release tags. Keep the checkout, build output and installation separate. If you already cloned the repository in the quickstart, skip the first block.

```bash
git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src
cd trailcam-src
git rev-parse HEAD
git status --porcelain
```

Compare the full commit ID with the revision you reviewed. Start from that clean, trusted checkout with `python3` pointing to the intended interpreter. Use a new directory for [schema 5](OPERATIONS.md#sqlite-schema-5). The default is `~/trailcam-smtp-bridge`. The parent must exist. The installer refuses an existing path, even an empty directory or a dangling symlink.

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

The builder exports committed `HEAD`. Keep the printed digest with this exact ZIP and commit. A rebuild may have a different digest. The installer checks the bundle and fetches the pinned dependencies separately. Run `inspect-fresh` before editing or starting anything. If installation fails, inspect the incomplete target and choose a fresh path for a retry.

**The worker stays stopped.** Installation makes no provider or camera requests and sends no mail. Keep the matching checkout and a Python interpreter outside the installation for maintenance. In a new shell, set `INSTALL` again to your absolute installation directory.

## Private directory layout

| Relative to `$INSTALL` | Mode | Purpose |
| --- | --- | --- |
| `.venv/`, `config/` | `0700` | Installed runtime and private settings |
| `data/`, `media/`, `logs/` | `0700` | Queue and lock after first use, managed images and optional logs |
| `backups/`, `artifacts/` | `0700` | Backup groups and retained program |
| `config/config.toml`, `config/.env` | `0600` | Camera and mail configuration, credentials |
| `install-info.json`, `artifacts/current.zip` | `0600` | Completion record and exact installed ZIP |

The installation root is also `0700`. Keep the entire tree outside source control.

## Account camera discovery

Fill in only the [provider credentials](CONFIGURATION.md#credentials) you use. Stop any worker and close the matching phone app. Run the command for each account you own.

```bash
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ucon \
    --secrets-file "$INSTALL/config/.env" --tz Europe/Berlin
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ubox \
    --secrets-file "$INSTALL/config/.env" --tz Europe/Berlin
```

Without `--check-modes`, `devices` logs in and reads the cloud device list only. It needs no TOML or queue, opens no relay, never wakes a camera and sends no mail. `--tz` formats the table's last activity. Since this command obtains no reader media evidence, `PHOTO`, `VIDEO` and `CAPTURE_MODE` remain `unknown`; it never infers them from the account or camera model. Append `--toml` to either command for private `[[cameras]]` blocks with `enabled = false`. Both `media_mode` choices are commented suggestions and no active mode is written. Uncomment at most one as a processing wish, or leave the field absent for the due legacy workflow. Check each UID, alias, camera clock and placeholder route before enabling, and review the [executable path matrix](CONFIGURATION.md#automatic-media-mode). Usage and diagnostic notices stay on `stderr`; stdout remains directly parseable TOML. Keep all output private, including generated TOML.

### Optional read-only camera inspection

Add `--check-modes` to either command to inspect each listed camera voluntarily. **This can wake cameras and consume battery and mobile data.** Stop any running worker and close the matching provider app first; strictly one active client per account applies, and the command has no worker database, so it cannot check or clear worker state or persisted locks — stop the worker yourself. A warning with these hints is printed to `stderr` before the first camera access.

```bash
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ucon --check-modes \
    --secrets-file "$INSTALL/config/.env"
"$INSTALL/.venv/bin/trailcam-smtp-bridge" devices --provider ubox --check-modes --toml \
    --secrets-file "$INSTALL/config/.env"
```

The inspection is read-only and serial: at most one bounded relay session per camera per invocation, at least 30 seconds between session attempts, one narrow SD inventory window (the last hour plus a 60-second grace) and a 30-minute total budget enforced as an absolute monotonic deadline. A session only starts when a conservative per-session upper bound of 120 seconds (including cleanup) still fits into the remaining budget; the bound is re-checked after relay discovery before the camera wake. Cameras that cannot conservatively fit into the remaining budget are reported as not inspected, and already reached results are preserved. It reads the current capture mode from the session's access reply and the bounded inventory metadata; it never changes settings, requests or downloads media, decodes video, sends mail or writes to the queue, cursor or progress state. The session protocol inevitably exchanges some data while opening, so no zero-data consumption is promised. For DL04 cameras the local socket is provably closed afterwards, but the remote release remains unconfirmed (known protocol limit, noted on `stderr`).

The columns keep four facts separate. `PHOTO` and `VIDEO` (`yes`, `no`, `unknown`) describe independently validated capability evidence for this camera; both may be `yes`. In this version the inspection obtains no media evidence, so both stay `unknown` — SD rows, companion images, empty cards and read errors prove neither a capability nor its absence. `CAPTURE_MODE` (`photo`, `video`, `unknown`) is a fresh read-only observation of the current setting, timestamped at session open and re-checked for freshness (900 seconds) at output time; it describes one setting, not a capability, and `--tz` only formats display times. The value is adopted only after the session's listing attempt, so a late contradiction during the inventory query still yields `unknown`, and no observation is adopted from a session with an identity break. A mode change never erases independently confirmed capabilities.

Per-camera failures are isolated: reachable results still appear, diagnostics use fixed sanitized labels and running numbers on `stderr` only, and a technical partial failure exits non-zero while the table or TOML remains usable. An operator interrupt (Ctrl-C) is honored at phase boundaries, at the reader's send boundary before the inventory request and immediately before the regular output; after cleanup it outputs no regular results and exits with code 130; the local close state may be unconfirmed and is not promised as successful. With `--toml`, stdout stays parseable even then, profiles remain `enabled = false`, and both `media_mode` options stay commented. A commented recommendation appears only when capability evidence is unambiguous and an implemented bridge path exists; the provider or current mode alone never selects a mode. Without `--check-modes`, discovery stays passive exactly as described above.

For server-assigned regional portals returned after login (`svcloc.api_dn`), the session-bound policy activates the three-label UBIA portal subdomains (`portal.ubianet.com`, `portal-*.ubianet.com`, `portal.ubiam.com`, `portal-*.ubiam.com`) for both `ucon` and `ubox` alongside the exact verified default hosts; all other hosts remain blocked. Login still uses only each provider's fixed login origin, and every regional request stays bound to that login's immutable authentication data and fixed API endpoints (device list for both providers, cloud event list for `ucon` only), using a fresh isolated connection to the validated IP with TLS/SNI pinning for each POST. Syntax, rule and session-binding errors are rejected before DNS resolution; non-public, mixed or malformed DNS answers are rejected after resolution and before connection, the regional warning or an authenticated POST. No redirects, shared-client fallback, fallback target or login bypass are permitted.

Before every regional POST, including refreshes, the fixed warning `WARNING provider=ubox category=unverified_regional_api_host verification=domain_only` is printed on `stderr`. This fixed warning means domain-only policy validation, not independent live verification of an individual regional host or a promise of regional or hardware support. It never appears on stdout, so `--toml` output remains clean. The optional local service log records this fixed warning but no target, address, credential or session data.

The commented second route shows how to add another mailbox or a [third-party image portal](CONFIGURATION.md#third-party-image-portals). Replace the example server and addresses, then put the password under `SMTP_PORTAL_PASSWORD` in `config/.env`.

## Debian and Proxmox LXC

Use an unprivileged container with systemd as PID 1 for service operation. Inside it, use a regular account. Check `python3 --version` (3.12+) and install matching `python3-venv`, `python3-pip` and, for Ucon and UBox clips, `ffmpeg`. For a user unit that survives logout and starts after reboot, have an administrator run `loginctl enable-linger "$SERVICE_USER"` for the installation owner. See the [historical LXC checks](../development/LXC.md).

Next, [configure the cameras and routes](CONFIGURATION.md) and [test the worker](OPERATIONS.md#foreground-and-continuous-runs).
