English | [Deutsch](../de/CONFIGURATION.md)

# Configuration

Edit `$INSTALL/config/config.toml` and `$INSTALL/config/.env` as the installation owner. Keep both at `0600` and out of Git, logs and support requests. The [TOML template](../../config/config.example.toml) starts with an **enabled example**. Replace or disable it before your first poll. The [credential template](../../config/.env.example) lists the separate account keys.

## Credentials

Write one literal UTF-8 `KEY=value` per line in `config/.env`. Everything after the first `=` is part of the value. Use separate comment lines, no `export`, quoting, substitution or shell expansion. Never `source` or publish this file. The loader requires an owner-only regular file (`0600` or read-only `0400`, at most 64 KiB) and rejects symlinks, malformed lines and duplicate keys.

| Keys in `config/.env` | Used for |
| --- | --- |
| `UCON_ACCOUNT`, `UCON_PASSWORD` | Ucon discovery, enabled Ucon cameras and Ucon history |
| `UBOX_ACCOUNT`, `UBOX_PASSWORD` | UBox discovery and enabled UBox cameras |
| `SMTP_PASSWORD`, `SMTP_PORTAL_PASSWORD` or another key named by `password_env` | Authentication for the corresponding SMTP route |
| `ALERT_SMTP_PASSWORD` | Optional independent alert account when referenced |

Use separate Ucon and UBox accounts. Mixed setups need both pairs. Keep each account exclusive to one client. Close the phone app during operation and stop the worker before manual account access.

The installed wheel has **no implicit `.env` path**. The generated systemd unit sets `TRAILCAM_SECRETS_FILE` to the absolute file path. For manual runs use `export TRAILCAM_SECRETS_FILE="$INSTALL/config/.env"`. On `devices` and `video-jpeg`, `--secrets-file` takes precedence. The legacy `UCON_SECRETS_FILE` is ignored. Only a source checkout can fall back to its root `.env`.

An explicit file must exist. Even empty file values override environment values. Absent keys can fall back to the process environment during normal operation. Interactive `devices` can prompt for missing account values. The [offline check](#offline-preflight) requires all enabled credentials in the file.

## Global settings

### Photo email time zone

Put `timezone = "Europe/Berlin"` (the default) **before the first table**. This top-level IANA zone controls capture times in photo subjects and bodies and signal observation times in the body. The parser rejects `mail.timezone` and unknown tables such as `[retry]`. Use the settings below.

### Mail language

Put `mail_language = "de"` or `mail_language = "en"` **before the first table**. Omitting the key and setting it explicitly to `"de"` both select German. One global choice applies to every camera, SMTP route and alert: subjects, plain-text bodies, grouped sections, video-derived labels, footers and health alerts. There is no per-camera, per-route or per-alert override, environment variable or CLI option. Tools without a TOML configuration retain the German default.

Only the exact lowercase strings `"de"` and `"en"` are valid. Empty or padded values, other capitalization, other languages and non-string TOML values are rejected without normalization. The [offline check](#offline-preflight) reports the configuration error without echoing the value and configured delivery stops before network access, SMTP submission or queue writes.

Examples for the same capture instant are `Wildkamera Cam_1 - 15.01.2026 14:52:05 MEZ` in German and `Trail camera Cam_1 - 2026-01-15 14:52:05 CET` in English. Groups use `1 Originalbild`, `2 Originalbilder` and `bis` in German, but `1 original photo`, `2 original photos` and `to` in English; section headings are `Bild 1` and `Image 1`. File sizes use `264.116 Bytes (258 KiB)` or `264,116 bytes (258 KiB)`. Missing values and nested boolean values are localized as `unbekannt`, `ja`, `nein` or `unknown`, `yes`, `no`.

The selected language does not change the IANA zone, daylight-saving transitions, the separate signal-observation time or footer-zone precedence. Alert timestamps remain explicitly UTC with `+00:00`. Delivered names, free-text tags, IDs, filenames, codes and checksums are not translated. After a restart, the choice applies to newly prepared messages only: accepted deliveries, uncertain attempts, existing evidence and holds remain unchanged and a language change does not trigger resending.

### Health alerts

Set `enabled = true` in `[alerts]` and start the worker with `--send-alerts`. Configure an independent `[alerts.smtp]` account with `host`, `port`, `from`, `to` and, for authentication, `username` and `password_env`. Only certificate-verified `security = "starttls"` (587) or `"tls"` (implicit SSL/TLS, 465) is allowed. The parser rejects `allow_insecure_auth` in `[alerts.smtp]`, even when set to `false`. Alert subjects begin with `Wildkamera: ...` in German and `Trail camera: ...` in English. The manual test uses `Wildkamera: Test der Fehlerbenachrichtigung` or `Trail camera: Health alert test`; failure, repeat and recovery subjects and body labels follow the same global language.

- Provider login and API failures default to `login_minutes = 15` and `api_minutes = 30`. A confirmed login rejection persists even without more attempts.
- Repeated camera download or decode failures must span `camera_hours = 24`. A successful UBox scan, even an empty one, clears the failure. Idle polling alone cannot confirm recovery.
- Set `inactivity_warning = true` in a camera profile to warn after `inactivity_days = 7` (1–365). A fresh cloud activity reading is required. Inactivity alone cannot establish that the camera is offline.
- `repeat_hours = 24` spaces reminders. `retry_minutes = 60` applies to known submission failures. `recovery = true` permits a recovery notice for an announced incident. An uncertain recovery notice is never repeated.

To validate the alert settings locally, run `"$INSTALL/.venv/bin/python" -m trailcam_smtp_bridge.health_alerts --config "$INSTALL/config/config.toml"`. Adding `--send-test` sends one real test message through the enabled account.

### Retries and logging

| Section | Defaults and effect |
| --- | --- |
| `[download_retry]` | `initial_minutes = 5`, `max_minutes = 360`. Delays double up to the cap. UBox starts at twice the initial interval. |
| `[smtp_pacing]` | `interval_seconds = 30` between SMTP attempts across the queue, including alerts. This survives restarts and is independent of `--interval`. |
| `[logging]` | `max_mib = 5`, `backups = 5`, `retention_days = 30` for the optional private `--log-file`. The unit defaults to journald. `--log-level DEBUG` requires a file. |

### Retention

`[retention]` defaults to `enabled = true`. Image and event cleanup runs with `--send` or `--cleanup`. An explicit `--cleanup` conflicts with disabled retention.

- `automatic_days = 90` limits automatic intake, downloads and sending by capture age even with cleanup disabled. Cleanup expires older open assignments, including paused routes. Definitely unsent images can expire. Uncertain deliveries and size holds protect their evidence.
- Cleanup verifies the managed original or base JPEG and waits for all routes to finish or expire. The template's `sent_image_hours = 24` runs from the **latest** acceptance, including resends. Use either hours or the older `days` setting (default 1). Manual exports are separate.
- `metadata_days = 90` counts from capture, `delivery_receipt_days = 90` from acceptance and `incomplete_days = 7` covers registered incomplete attempts. Evidence checks still apply.
- `telemetry_days = 90` limits observation history. Pruning runs at startup and hourly, independently of image cleanup and `retention.enabled`.

## Camera profiles

Start with [`devices --toml`](INSTALLATION.md#account-camera-discovery). Set `name`, `provider`, `uid` and `enabled` explicitly in each `[[cameras]]` block. Only `provider = "ucon"` and `provider = "ubox"` are valid, even for disabled profiles. Each alias must be unique (1–64 ASCII letters, digits, `_` or `-`). The raw UID must be unique within its provider. `enabled` defaults to `true` if omitted. The worker needs at least one enabled camera. The optional `media_mode` states the desired automatic processing, which is distinct from camera capability and path availability; see [Automatic media mode](#automatic-media-mode).

This example stays disabled until you replace the placeholders, verify the clock and enable it. Edit existing tables in place.

```toml
[[cameras]]
name = "REPLACE_WITH_ALIAS"
provider = "ucon"
media_mode = "photo"
uid = "REPLACE_WITH_CAMERA_UID"
enabled = false

[cameras.download]
reader = "native"
camera_timezone = "Europe/Berlin"

[[cameras.smtp_routes]]
name = "archive"
host = "smtp.example.invalid"
port = 587
security = "starttls"
from = "sender@example.invalid"
to = "archive@example.invalid"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
max_message_bytes = 10485760
```

Every enabled camera needs `reader = "native"` and the **actual IANA zone of its clock** in `[cameras.download]`. Check the zone independently. The mail zone and `history --tz` cannot supply it. Replace any previous SDK setting manually.

### Automatic media mode

`media_mode` is the **requested processing**, not a hardware capability report. Exactly `photo` and `video_jpeg` are valid spellings for either provider, including disabled profiles and offline checks. Empty values, surrounding whitespace, other spellings, `auto`, unknown modes, numbers, booleans, lists and tables are invalid. A misplaced field (for example inside `[cameras.download]`, `[cameras.video_jpeg]` or a route) is also rejected.

Configuration syntax and executable transport are separate:

| Provider | `media_mode = "photo"` | `media_mode = "video_jpeg"` |
| --- | --- | --- |
| `ucon` | Implemented: cloud photo event, unique SD assignment, native original | Valid wish, but no implemented bridge path; passive trigger and durable progress remain open |
| `ubox` | Implemented and offline-verified: passive activity hint, independent SD selection, verified type-3 original transfer; **not live-verified on the reference devices** | Implemented: passive activity hint, complete verified SD clip, JPEG after session end |

For an enabled profile with an unimplemented path, the worker reports `reason=path_not_implemented` before that camera's intake, cursor or relay access. It does not create undeliverable jobs or advance that camera's cursor. Other profiles continue, and already verified local media can still be delivered. The run reports a failure. Disabled profiles may retain either valid wish. The offline configuration check rejects an enabled profile whose explicit wish has no executable path.

A missing field remains undetermined; there is no provider default. Existing profiles keep their previous behavior only through actually due, already supported work: a Ucon cloud photo event can use the native original planner, and due UBox activity can use the verified clip workflow. Idle cycles do not select a mode or wake a camera. If multiple contradictory candidates ever exist, the bridge refuses the ambiguous choice rather than silently selecting one. An explicit wish is never overwritten, and unknown capability alone does not block a proven path.

#### Camera evidence and processing are four different facts

| Fact | Meaning and source |
| --- | --- |
| Account and connection | `provider` determines login, session, API, transports and the canonical `{provider}:{raw_uid}` camera key. The same raw UID under Ucon and UBox remains isolated. |
| Capture capabilities | Photo and video are evaluated independently for each canonical camera key as `confirmed`, `excluded` or `unknown`. No account-, model-, brand-, firmware-, alias- or list-position inheritance is allowed. |
| Current capture mode | A time-limited read-only observation such as `photo`, `video` or `unknown`. A mode change does not erase a confirmed capability. |
| Bridge processing | `media_mode` states the desired route. The executable path additionally requires the correct event source, safe reader, queue, provider session and refresh. |

Only an integrity-checked independent original photo or a complete verified clip observed during an already due read confirms the corresponding capability for exactly that camera. Confirmation occurs after the existing integrity checks. A listed SD candidate, missing entry, failed fetch, unimplemented reader, manual import, SMTP receipt, rendered JPEG or video companion image is not sufficient evidence. No current cloud or relay field is allowlisted as an explicit capability exclusion, so missing evidence remains `unknown` rather than being inferred as `excluded`.

Both readers' existing read-only access-reply mode observations are retained. Unknown, incomplete, conflicting and stale mode reports do not select another processing path. Evidence is kept separately per camera for the current worker run. A restart starts at `unknown` unless a future separately reviewed source provides durable provenance; this change adds no database or schema state. Detection adds no login, API, relay, SD or probe request and never wakes a camera.

The optional [`devices --check-modes`](INSTALLATION.md#optional-read-only-camera-inspection) inspection can inform your choice outside the worker: it observes the current capture mode read-only and prints `PHOTO`/`VIDEO` as `yes`/`no`/`unknown`, the output labels for the internal `confirmed`/`excluded`/`unknown` states. In this version it obtains no media evidence, so both capabilities stay `unknown` and no recommendation is generated. Generated TOML adds a commented `media_mode` recommendation only when capability evidence is unambiguous (exactly one capability confirmed and the other excluded) and the path matrix above shows an implemented path for that provider. The provider, account type or current mode alone never select a mode, ambiguous or missing evidence leaves both options commented, and an explicit operator wish is never reinterpreted.

The following synthetic example shows two cameras in the same Ucon account; it is not a device discovery or hardware approval:

| Camera | Photo capability | Video capability | Current mode | Requested processing | Executable bridge path |
| --- | --- | --- | --- | --- | --- |
| A | `confirmed` | `unknown` | `video` | `photo` | Available: Ucon native original |
| B | `unknown` | `confirmed` | `photo` | `video_jpeg` | Missing: reports `path_not_implemented` |

`provider` still determines account, portal, session, telemetry and camera identity. `media_mode` adds no component to queue, route, recipient or event keys, so stored identities remain unchanged. `[cameras.video_jpeg]` contains render parameters only and never selects a mode. `[cameras.download].reader`, the SMTP route field `mode`, `mail_language`, time rules and footers remain independent. Manual `video-jpeg`, `history` and local tools keep their previous function; automatic processing is not an additional filter for manual inputs or existing deliveries.

The bridge never changes camera settings or wakes a camera to detect a mode. During an already scheduled native read, either reader can report its current mode without changing the verified capabilities or selecting a different medium.

### Ucon photos

Set the DEATTI DL04 to photo mode. The native reader checks capture mode read-only during a session and warns on `capture_mode=video`. Ambiguous SD matches, repeated local times or filename mismatches stop the read. See [delivery timing](OPERATIONS.md#dl04-downloads).

The worker reads at most one original or clip per camera per cycle. For `history --download`, `--batch-limit` overrides `[cameras.download]` `batch_limit`, then the global `[download]` `batch_limit` (default 3, range 1–100). A selection over the remote limit stops before waking the camera.

### UBox PIR clips

On XEGA XG-23 and WOLFANG WT08 choose motion-triggered PIR video. Supported durations are **5 s / 10 s / 20 s**. We recommend **10 s** for two panels and weak 4G. **24/7 full-time recording (*Vollzeitvideo*) is unsupported.** Long segments can exceed 1,800 decoded frames, 32 MiB or the 45 s transfer deadline.

The first `latest_active_utc` sets a baseline. Passive polling and idle restarts with no backlog never wake the camera. With `--download`, new activity or a backlog can trigger a bounded, single-clip P4P session. The worker closes the relay before running FFmpeg and removes the temporary MP4 afterward.

`SELF_ACTIVITY_GRACE_S = 30` seconds filters activity echoes after logout. Motion in this window may wait for a later trigger. In [live checks](../development/TEST_EVIDENCE.md#mixed-provider-3-camera-live-acceptance-2026-12-26), a delayed 4G sleep update about 80–110 s later triggered at most one extra bounded empty SD scan per download, without a wake loop.

### UBox original photos

With `media_mode = "photo"` on a UBox camera, the worker uses the same passive `latest_active_utc` hint and the same bounded relay session as for clips, but selects independent SD photo candidates (length `65535`, event type `4`, raw source `4`, status `1`) and requests the **type-3 original** instead of a clip or companion JPEG. This path is **implemented and offline-verified** with synthetic vectors and simulated counterparts; it is **not live-verified** on the XEGA XG-23 or WOLFANG WT08 reference devices, which are video-only and rejected a type-3 request live. See [the development note](../development/UBOX_ORIGINAL_PHOTOS.md).

Behavior notes:

- **Battery and data cost.** A due hint can wake the camera for one bounded session and at most one original per camera and cycle, exactly like the clip path. Video-only devices find no photo candidate; a bounded recheck (at most 180 seconds, anchored to the hint) catches delayed SD visibility, then the hint is absorbed and the camera does not wake again until new activity.
- **No silent switching.** An unset `media_mode` keeps only due legacy work (UBox: the verified clip workflow). The bridge never switches between photo and video on its own.
- **Mode changes.** Photo and video due-ness are tracked independently. Switching modes neither consumes nor wakes the other mode's open work: open photo seconds remain due when returning to photo mode without new movement, and an open clip series never wakes photo mode. Genuinely new activity always reaches the configured mode even when the other mode still has open work. Activity reported between the SD listing and local close remains due, repeated hints are idempotent, and a failed refresh does not hide a later report. Refresh defers only the completing camera's hint until after completion; an identical hint whose exact second was processed opens no extra session, while a different or later hint remains due. Durable per-second evidence prevents duplication. Installations updating from an earlier version keep draining existing pending work automatically.
- **Failing candidates.** A permanently invalid original (identity conflict, invalid data, checksum mismatch) is skipped after three recorded attempts so the next eligible second is processed; transient transport errors retry with backoff. A photo failure's persisted backoff does not wake video or unset mode; genuine legacy video retries keep their existing behavior.
- **Originals stay byte-identical.** The archived original is the verified JPEG; footers render only on the per-route copy, and no video header or video marking is applied. Two proven originals at adjacent seconds (T and T+1) do not block each other.
- **Evidence limits.** A listed SD row, a companion JPEG (type 2), a video, or a rejected type-3 attempt is not positive photo evidence. Only a fully validated, durably stored original confirms photo capability for that camera.

### Video-derived JPEGs

Automatic UBox processing and manual [`video-jpeg`](OPERATIONS.md#manual-video-conversion) share `[cameras.video_jpeg]`. Explicit CLI options override these defaults for one invocation.

| Keys and defaults | Effect |
| --- | --- |
| `max_panels = 2`, `separator_px = 4` | Stack 1–3 full-resolution frames in time order with a black gap of 2–4 px. |
| `min_score = 0.003`, `secondary_min_ratio = 0.25` | Require coherent motion and sufficient relative strength for further frames. |
| `min_separation_s = 2.0`, `warmup_frames = 2` | Separate motion peaks and skip initial frames for scoring. |
| `target_mime_bytes = 7340032` | Keep the complete serialized MIME message strictly **< 7 MiB** by default, including headers, body, Base64 and footer. |
| `initial_quality = 85`, `quality_step = 8`, `min_quality = 35` | Reduce JPEG quality by 8 at each step, ending at 35. Measure the whole message after each encoding. |

Each clip yields one JPEG per message, even on a grouped route. See the [video delivery tests](../development/TEST_EVIDENCE.md#automatic-ubox-clip-intake-and-sqlite-schema-4-2026-12-26). Without clear motion the bridge selects one usable frame. A decode failure sends nothing. Automatic attachments use `YYYYMMDD_HHMMSS_<alias>_video.jpg` and the header `X-Trailcam-Source-Kind: video-derived`.

Subject and body wording follows `mail_language`, but the header remains exactly `X-Trailcam-Source-Kind: video-derived` in both languages. Mail filters for video-derived JPEGs should match this technical header rather than localized subject or body text. Internal values such as `video_derived`, `classification` and `fallback_reason` also remain unchanged.

## Named SMTP routes

Add one `[[cameras.smtp_routes]]` per destination, even for a single mailbox. Every camera needs a route and every enabled camera needs an enabled route. Photo subjects use the capture time and start with `Wildkamera <name> - ...` in German or `Trail camera <name> - ...` in English. Grouped routes localize the original-photo count, range conjunction and per-attachment section headings as described under [Mail language](#mail-language).

| Keys | Rules |
| --- | --- |
| `name`, `enabled` | Unique route name per camera, same syntax as the alias. Enabled by default. |
| `host`, `port`, `security` | Host without URL scheme, port 1–65535. Use `"starttls"` (default 587), `"tls"` for implicit SSL/TLS (465) or `"none"` for plain SMTP (25). The strings `"ssl"` and `"plain"` are invalid. |
| `from`, `to` | Use `from` for the sender and `to` for the recipient, one bare address each. Duplicate recipients within one camera are rejected case-insensitively, including disabled routes. |
| `username`, `password_env` | Set both for authentication or omit both. `password_env` names a key in `config/.env` such as `SMTP_PORTAL_PASSWORD`. Keys start with an ASCII letter or underscore and contain only ASCII letters, digits and underscores. A literal `password` key is invalid, even on disabled routes. |
| `allow_insecure_auth` | Boolean, default `false`. Only `security = "none"` with `username` and `password_env` permits `true`. With plain SMTP, authentication is blocked unless you explicitly set it to `true`. |
| `mode`, `limit` | `"single"` by default. `"grouped"` combines originals from one camera, up to `limit` (default 3, range 1–10). Live grouped acceptance is still open. |
| `max_message_bytes` | **10 MiB = 10,485,760 bytes** by default for the entire serialized message. The separate original JPEG limit is 16 MiB. A smaller server-advertised `SIZE` also applies. |

### Third-party image portals

Use the `portal` route in [examples 2 and 3](../../config/config.example.toml) with the server, port and addresses supplied by your portal. Keep `mode = "single"` (the default) for one image per message. If several cameras share a recipient, set `image_footer = { enabled = true }` on each portal route to [identify the camera](#image-footer).

Prefer certificate-verified STARTTLS or TLS. **Plain SMTP exposes images, metadata and any login credentials to anyone who can read the connection.** Only if the server offers no working verified TLS and you accept this risk, set `security = "none"` and the server's plain SMTP port. If it requires a login, also set `allow_insecure_auth = true`, `username` and `password_env = "SMTP_PORTAL_PASSWORD"`. Store the password under that key in `config/.env`. For a relay without authentication, omit all three login settings.

The standalone SMTP probe and queue sender use `SMTP_ALLOW_INSECURE_AUTH=true` only with `SMTP_SECURITY=none` and `SMTP_USERNAME`. Unset, empty or `false` keeps the protection on. Values are case-insensitive. Other values fail validation. This variable never enables authentication for a camera route.

Independent portals such as Revierwelt can receive images through these standard SMTP options when you provide your own endpoint and credentials. The bridge includes no portal presets or credentials. See the [Legal & Non-Affiliation Notice](../../README.md#legal--non-affiliation-notice).

### Changing a route

The first intake freezes the active route names and recipients for each event. A route name stays bound to its mailbox even after pruning. Use a new name for a new mailbox. New routes apply to new events. Renaming or disabling a route pauses old assignments while their age continues to advance. To resume, restore the original name and recipient before expiry. Host, port or security changes affect future attempts. A new name for the same mailbox preserves earlier acceptances and unresolved attempts.

## Image footer

Set `enabled = true` in `[cameras.image_footer]` or only in `[cameras.smtp_routes.image_footer]` beneath a selected route. The default is off. Each route inherits missing fields individually. The optional footer `timezone` falls back from route to camera footer, then `camera_timezone`, then the global zone.

The strip below the full image shows the alias, capture time, event battery (UBox uses the device snapshot) and latest observed raw signal code. Missing values appear as `-`. Its date and zone abbreviation follow `mail_language`, while the alias, battery and `BAT`/`SIG` markers stay compact and unchanged. The mail body dates the signal separately and uses the same language; the private footer receipt stores the text of the actual sent copy. Both providers update the current snapshot and store at most one `camera_telemetry_history` sample per camera every 900 seconds, even across restarts.

Local originals and base JPEGs remain byte-identical. Native SD photo originals may reach **60 million pixels** (JPEG only, at most 16 MiB); generic cloud images and every video-derived JPEG keep the previous **40 million pixel** limit. Only the internally rendered footer copy may reach **66 million pixels** including the strip, and 66 million is never an input limit. A photo whose EXIF orientation (tag 274) is a whole number from 1 to 8 is aligned in memory before the upright strip is placed below the full scene; the copy carries no orientation, GPS or XMP metadata, so no client-side rotation remains. A missing tag or the value 1 leaves the scene unchanged. Invalid or unreadable orientation values, a rendering or validation error, or an oriented canvas that would exceed 66 million pixels (such as a very wide panorama) leave the affected message unsent. Automatic delivery retries preparation after five minutes without downloading again or silently omitting the footer. Independently of the pixel limits, the JPEG byte limits (16 MiB per SD original, 8 MiB per cloud image) and the serialized `max_message_bytes` (10 MiB by default, including transfer encoding) still apply.

## Offline preflight

From the matching source checkout, use the installed interpreter and the `INSTALL` path from [installation](INSTALLATION.md).

```bash
PYTHONPATH="$PWD/src" "$INSTALL/.venv/bin/python" -B deploy/config_compatibility.py \
    --config "$INSTALL/config/config.toml" --secrets "$INSTALL/config/.env"
```

This checks syntax, profiles, the exact `mail_language` value and required file values without queue writes or network traffic. Invalid or misplaced language keys are rejected even in disabled profiles; the standalone alert parser uses the same top-level validator without requiring a camera entry. The check cannot confirm passwords or delivery. Continue with a [foreground test](OPERATIONS.md#foreground-and-continuous-runs).
