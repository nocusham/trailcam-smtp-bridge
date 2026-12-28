# Optional read-only device inspection (`devices --check-modes`)

This note records the sources, bounds and limits of the optional per-camera inspection added for the "Extend account camera discovery" slice of #85. It is offline software evidence only: no camera, account, relay or regional endpoint was contacted, and no hardware or production approval follows from it. Additional hardware validation remains tracked in #89.

## Command shape

`trailcam-smtp-bridge devices --provider ucon|ubox [--toml] [--check-modes]` keeps the existing login, authenticated device list, provider/session binding, regional API rules, transport, redirect ban and credential handling. Without `--check-modes` the command remains a pure cloud query: no relay search, no camera reader, no SD query and no implicit check through `--toml`, worker, installation, history, configuration check or delivery. The inspection module is imported lazily only when the flag is present, so passive use gains no dependency on native readers, `kcp`, Pillow or FFmpeg.

With `--check-modes` the command prints a battery/mobile-data cost warning and the one-active-client reminder to `stderr` before the first camera access, then inspects each uniquely identified camera **serially** with at most one bounded read-only session per camera per invocation.

## Sources and what they prove

| Source | What it proves | Inadmissible conclusions |
| --- | --- | --- |
| DL04 access reply capture-mode byte (`parse_capture_mode`, allowlisted values only) | The current capture-mode setting observed during this bound session | Photo or video capability, mode persistence, hardware support for other models |
| UBox access reply (same strict parser via `UBoxReader`) | The current capture-mode setting observed during this bound session | Same exclusions as above |
| DL04 SD inventory pages (`dl04_sd` complete, validated lists only) | Recordings existed inside the requested window with their wire types | Standalone photo capability (companion JPEGs exist), absence of capability from empty or failed lists |
| UBox `pages()` / `unique_videos` inventory | Video rows inside the window after the existing filters | Any statement about standalone photos; the filtered video inventory alone cannot prove or disprove photo capture |
| #99 evidence sources (`native_original`, `ubox_verified_clip`) | Capability confirmation after full integrity checks | Usable by this inspection: both require media retrieval, which `--check-modes` never performs |
| Explicit capability exclusion (`observe_explicit_exclusion`) | Only a validated, documented exclusion feature | No current production cloud or relay field is allowlisted, so no `no` result is produced |
| Cloud `dynamic_info` telemetry | Online state, battery, signal, last activity | Any capability or mode statement |

**Consequence:** the current protocol state safely yields only the capture mode. A real inspection therefore reports `PHOTO=unknown VIDEO=unknown CAPTURE_MODE=photo|video|unknown`. The `PHOTO`/`VIDEO` columns map the internal `confirmed`/`excluded`/`unknown` states to `yes`/`no`/`unknown` exclusively at the output boundary; both capabilities may be confirmed simultaneously, and a mode change never erases an independently confirmed capability. Mode freshness is re-checked at output time (`MODE_FRESH_SECONDS = 900`), including for long camera lists.

SD rows, filenames, lengths, preview images, companion JPEGs, cloud events and offered bridge paths never prove a complete capability, and no opposite capability is derived from them. Offline devices, empty cards, missing permissions, read or timeout errors and missing transport implementations never prove `no`. An independently valid mode observation survives a pure list failure; an identity break adopts no observation from that session.

## Session bounds

- One session per uniquely bound camera per invocation; cameras are processed serially, never in parallel; no retries, no second login, no second list on the same binding (the readers enforce this).
- Relay search reuses the existing checked mechanisms: `discover_relays` (Ucon) and `p4p_relay.discover_relay_endpoints` (UBox) with their directory quorum, pins and timeouts.
- Ucon uses the bound `DL04Reader` with `listing=True` inside the existing `ReadSession` lifecycle; UBox uses `UBoxReader.open()`, the metadata from `pages()` and a guaranteed `close()`. The worker download functions are never called, and no private probe script is a runtime dependency.
- Exactly one narrow SD window per camera: `[now - 3600 s, now + 60 s)` UTC (`SD_WINDOW_S`, `SD_END_GRACE_S`). Only complete, validated lists are processed; `--tz` is the display zone, not evidence of the camera clock.
- A minimum gap of 30 s (`SESSION_GAP_S`, mirroring `ubox_download.MIN_SESSION_GAP_S`) separates consecutive session attempts for both providers, measured with a monotonic clock between sessions.
- A total monotonic budget of 1800 s (`TOTAL_BUDGET_S`) is checked between sessions; cameras not reached within the budget are reported as not inspected. Each reader phase keeps its own internal deadlines, so a timeout never leaves a reader running in the background.
- Sessions and sockets are closed after incomplete opens, errors, aborts, timeouts and empty inventories. If the local close is uncertain, no further session starts; with a proven local close, remaining valid cameras continue after a local device fault.
- Known DL04 limit: the logout echo cannot confirm remote release. Only this exact case (completed listing plus proven local socket close) is absorbed and reported as a fixed note; identity and protocol errors are never swallowed.

## Read-only guarantee and honest limits

No settings change, mode switch, test capture, live view, file offer, original/clip/preview download, decoding, FFmpeg call, SMTP, local media, queue, cursor, progress or telemetry write occurs. No media is requested; tests assert the exact control-request sequence and that `original()`/`clip()` are never called. The session protocol inevitably exchanges some data while opening (wake, bind, settings, stop-live and list requests, plus camera-pushed frames the readers discard); **no zero-data consumption is promised**. Reader and sub-library output is captured and discarded so `--toml` stdout stays parseable.

`devices` has no worker database: the command creates no queue, resets no lock and claims no knowledge of persisted locks. The operator must stop the worker and close the provider app; the command cannot verify or clear worker state. No cache persists between invocations, and each run starts from `unknown` evidence.

## Errors, output and TOML

- Per-camera failures are isolated with fixed sanitized labels (for example `camera_open_timeout`, `camera_list_incomplete`, `camera_credentials`) and running numbers only; no UIDs, names, addresses, credentials, headers, URLs, raw data, filenames, tracebacks or unfiltered exception text appear in diagnostics. Existing regional warnings are preserved.
- Exit codes follow the existing CLI style: `0` when every reached camera completed, `1` on technical partial failure (usable table or valid TOML is still produced, plus a sanitized `stderr` summary), `130` on operator interrupt after cleanup. An unknown evidence value alone is not a technical error.
- With `--toml`, stdout remains `tomllib`-parseable even on partial failure; profiles always stay `enabled = false` and both `media_mode` options stay commented without opt-in evidence.
- A commented `media_mode` recommendation is added only when capability evidence is unambiguous (exactly one capability `confirmed` and the other `excluded`) **and** the shared #99 path logic (`media_paths.download_path`) shows an implemented path for the generated profile shape. Ambiguous, conflicting or insufficient evidence, a missing path, the provider alone or the current mode never produce a recommendation and never reinterpret the operator's wish.

## Tests and their limits

- `tests/test_device_inspection.py` covers identity validation, fixed error labels, window bounds, the output-boundary mapping, the recommendation rule, runner serialization/gap/budget/stop behavior with a fake clock, and real `DL04Reader`/`UBoxReader` sessions against the existing in-memory relay fixtures with real parsers: mode photo/video/unknown, empty and incomplete inventories, list failure keeping the mode, identity break adopting nothing, missing credentials, offline cameras, close failures, uncertain local close, keyboard interrupt cleanup and two-camera isolation.
- `tests/test_devices_check_modes.py` drives the real CLI with synthetic cloud transports and reader peers: all four passive variants (zero relay/reader/queue/SMTP calls), active table and TOML variants for both providers, warning-before-first-access ordering, reversed list order, partial failure with parseable TOML and non-zero exit, blocked login 20005, invalid lists rejected before any camera access, mode freshness at output time, interrupt exit 130, abbreviated-option rejection, service dispatch and identical raw UIDs across providers.
- Synthetic capability evidence in these tests (for example the recommendation-rule cases) exercises only the evaluation and rendering logic; it is never presented as verified hardware support. No new production evidence source was added.

FFmpeg is not required by this path (no decoding occurs); FFmpeg-dependent tests elsewhere in the suite skip when it is unavailable, and those skips are independent of this change.
