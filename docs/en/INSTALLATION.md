English | [Deutsch](../de/INSTALLATION.md)

# Installation

## Requirements

Use Linux x86-64 and an unprivileged account that will own the installation and run the worker. Install Python 3.12+ with `venv` and `pip`, IANA time zone data, Bash, Git, `tar` and `sha256sum`. A C compiler and matching Python development headers are needed only if `kcp` has no compatible wheel. Building and installing can download packages.

For automatic UBox clips, put system `ffmpeg` with the appropriate decoder (HEVC for the tested cameras) on the service's `PATH`. Check with `ffmpeg -version` under the service account.

## Private source installation

The [source-only model (option 1)](../development/RELEASE_ROADMAP.md#private-dl04-source-builds) provides no public release ZIPs or release tags. Keep the checkout, build output and installation separate. If you already cloned the repository in the quickstart, skip the first block.

```bash
git clone https://github.com/nocusham/trailcam-smtp-bridge trailcam-src
cd trailcam-src
git rev-parse HEAD
git status --porcelain
```

Compare the full commit ID with the revision you reviewed. Start from that clean, trusted checkout with `python3` pointing to the intended interpreter. Use a new directory for [schema 4](OPERATIONS.md#sqlite-schema-4). The default is `~/trailcam-smtp-bridge`. The parent must exist. The installer refuses an existing path, even an empty directory or a dangling symlink.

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

`devices` logs in and reads the cloud device list only. It needs no TOML or queue, opens no relay, never wakes a camera and sends no mail. `--tz` formats the table's last activity. Since this command obtains no reader media evidence, `PHOTO`, `VIDEO` and `CAPTURE_MODE` remain `unknown`; it never infers them from the account or camera model. Append `--toml` to either command for private `[[cameras]]` blocks with `enabled = false`. Both `media_mode` choices are commented suggestions and no active mode is written. Uncomment at most one as a processing wish, or leave the field absent for the due legacy workflow. Check each UID, alias, camera clock and placeholder route before enabling, and review the [executable path matrix](CONFIGURATION.md#automatic-media-mode). Usage and diagnostic notices stay on `stderr`; stdout remains directly parseable TOML. Keep all output private, including generated TOML.

This build activates no additional regional UBox API domain family; only the existing exact verified hosts are accepted. The implemented session-bound policy remains fail-closed while namespace-control and API-purpose evidence is incomplete. Any future regional approval would remain bound to the login's immutable authentication data and fixed device-list request, with a fresh isolated connection for each POST. Syntax, rule and session-binding errors are rejected before DNS resolution. Non-public, mixed or malformed DNS answers are rejected after resolution and before connection, the regional warning or an authenticated device-list POST. No shared-client fallback, fallback target or login bypass is permitted.

A future separately reviewed activation would print `WARNING provider=ubox category=unverified_regional_api_host verification=domain_only` on `stderr` before every regional device-list POST, including refreshes. This fixed warning means domain-only policy validation, not independent verification of a host or a promise of regional or hardware support. It never appears on stdout, so `--toml` output remains clean. The optional local service log records this fixed warning but no target, address, credential or session data.

The commented second route shows how to add another mailbox or a [third-party image portal](CONFIGURATION.md#third-party-image-portals). Replace the example server and addresses, then put the password under `SMTP_PORTAL_PASSWORD` in `config/.env`.

## Debian and Proxmox LXC

Use an unprivileged container with systemd as PID 1 for service operation. Inside it, use a regular account. Check `python3 --version` (3.12+) and install matching `python3-venv`, `python3-pip` and, for UBox, `ffmpeg`. For a user unit that survives logout and starts after reboot, have an administrator run `loginctl enable-linger "$SERVICE_USER"` for the installation owner. See the [historical LXC checks](../development/LXC.md).

Next, [configure the cameras and routes](CONFIGURATION.md) and [test the worker](OPERATIONS.md#foreground-and-continuous-runs).
