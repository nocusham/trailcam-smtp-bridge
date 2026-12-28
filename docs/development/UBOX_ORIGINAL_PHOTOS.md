# UBox original photos and passive intake (#85.6b)

Scope: #85.6b, based on `ea50f9f4b9fdccb0bf72c0cbe4b0845cc3d76f00` (merge of #102).
This slice is offline and synthetic-only. It adds no hardware or production approval.
The UBox original-photo transfer and the passive photo trigger are **not** positively
live-verified on the available UBox reference devices (XEGA XG-23, WOLFANG WT08), which
are video-only (`uconmode=0`, type-3 request rejected live). See [UBOX_RESEARCH.md](UBOX_RESEARCH.md)
and [TEST_EVIDENCE.md](TEST_EVIDENCE.md).

## Evidence terms (kept strictly separate)

| Term | Meaning | What it does not prove |
| --- | --- | --- |
| `media_mode = "photo"` | Operator wish in the profile | Camera capability |
| `CAPTURE_MODE` | Time-bounded observation from an access reply | Supported modes |
| SD row | Candidate from a complete inventory | Original photo |
| Verified `Original` | Independently validated complete transfer | Other seconds or models |

No model, manufacturer, firmware, resolution or UID-prefix filter is added anywhere.

## Protocol assumptions (ported, not live-verified for UBox photos)

The UBox transport in `camera/ubox_relay.py` and the type-3 reference in
`tools/ubox_probe.py` (`_MEDIA_TYPES`, `file_offer_request`, `file_data_request`,
`FileReassembler`) provide the verified video (type 1) and companion-JPEG (type 2)
sequences. For type 3 originals the following are **assumptions ported from the
verified DL04/Ucon original path** (`camera/dl04_original.py`, `camera/dl04_relay.py`,
`camera/dl04.py`), preserving the #92–#94 bounds; they are not observed on UBox photo
hardware:

- Offer/data sequence 260/261 and 262/263 with media type 3 (the UBox video path uses
  the same commands with type 1; the probe maps `still` to type 3).
- The offered original name carries the local capture-second prefix `YYYYMMDD_HHMMSS`
  derived from the SD second in the camera time zone; ambiguous local times (either
  fold) are refused (`dl04_original.motion_second`).
- Data blocks use the strict 24-byte header with block count, number, offset, payload
  length and zero padding (`dl04_original.OriginalBlocks`), allowing identical repeats
  and valid reordering, rejecting conflicting repeats and foreign/late frames.
- MD5 checksum, complete JPEG decode, byte/pixel/EXIF bounds and the local SHA-256
  receipt (`dl04.verify_original`, `cloud_image.validate_original`).

Only a fully validated `Original` crosses the storage boundary. No fallback to preview,
cloud image, live image, video frame or FFmpeg exists.

## State table (schema 4, one `ubox_intake` row per camera)

Schema 4 is retained deliberately: the update/rollback system keeps current state and
runs the previous runtime against it, so a schema-version bump would break rollback.
Photo and video therefore share the camera-level columns of `ubox_intake`
(`baseline_active_utc`, `pending_active_utc`, `last_scan_utc`, `last_session_utc`,
`failures`, `first_failure`, `last_failure`, `next_due`, `reason`). `more_clips` remains
video-only. No hidden JSON state, side files, foreign provider keys or negative times
are introduced. Durable per-second dedup lives in the existing evidence tables
(`downloads`, `events`, `delivery_marks`, `media_cleanup`, `historical_deliveries`)
via `sd_photo_evidence.assess_photo_candidates`.

| Transition | Due signal | Window | Completion | Isolation |
| --- | --- | --- | --- | --- |
| Idle, first valid hint | none (baseline set) | none | baseline = hint | no wake |
| Unchanged/older/invalid hint | none | none | none | no wake |
| New hint, video mode | `pending OR more_clips` | `[max(start,last_scan-900,cutoff), now+60)` | one clip; `more_clips` if clips remain; else absorb pending | unchanged legacy |
| New hint, photo mode | `pending` only (ignores `more_clips`) | same shared window | one original; keep pending if new photo candidates remain; else absorb pending | open clip series alone (`more_clips=1`, `pending=NULL`) never wakes photo |
| Photo series T,T+1,T+2 | pending kept while candidates remain | overlapping window re-scan | oldest first, one per session, evidence-deduped | each candidate exactly once |
| Photo → video mid-series | video due rules | shared window | the video session may absorb the shared camera-level hint | remaining photo work is **deferred** until a sufficiently new hint, then recovered once via the overlapping window + evidence dedup; never duplicated (documented limit of the single shared row) |
| Video → photo with pending hint | photo due (`pending`) | shared window | at most one bounded session, then absorb | no reset, no burst |
| disabled → active | rows preserved (`INSERT OR IGNORE`) | from persisted `start_utc`/`last_scan_utc` | no reset | other cameras unaffected |
| explicit → unset | legacy due work only | legacy window | legacy rules | no silent photo↔video switch |
| crash / restart | persisted row + evidence | overlapping window re-scan | evidence-deduped resume | no double commit |

### Self-activity and session gap

- At least 30 s between sessions (`last_session_utc`), reserved before network I/O and
  preserved across crashes.
- Own P4P sessions advance `latest_active_utc`; hints within the 30 s self-activity
  grace update the baseline instead of pending. A post-session refresh is best effort;
  a refresh failure never re-triggers a stored photo.
- A hint that arrives while older work completes is not overwritten: completion absorbs
  at most the observed post-refresh activity into the baseline, and evidence-dedup
  bounds any overlapping recheck. The signal cannot distinguish own echo from a
  follow-up capture inside the grace window; this remainder is documented as a limit.

### Completion and empty inventories

- A complete empty inventory (or one with no new photo candidates) absorbs the pending
  hint; there is no periodic idle SD scan and no recheck loop.
- Delayed SD visibility is handled by the shared 15-minute overlapping window on the
  next hint, identical to the clip path. A photo that becomes visible only after its
  hint was absorbed is found on a later hint whose window covers it; this remainder is
  a documented limit of the activity signal.
- Permanently unsuitable candidates (identity conflict, invalid original) are bounded
  by the retry backoff and camera-incident health alerts, not by a tight wake loop;
  transient errors (timeout, unavailable, incomplete) retry with backoff while the
  hint is preserved.

## Photo identity and deduplication

- Photo item ID: `ubox-photo-{sd_second}`, derived only from the verified
  `Recording.start_time`. Existing `ubox-sd-{stamp}` clip IDs and manual `--clip-id`
  are unchanged. A freely chosen ID alone proves no origin.
- `downloads.UNIQUE(camera_uid, sd_time)` is the same-second guard independent of item
  ID and media kind. `sd_photo_evidence` recognizes both `ubox-sd-` and `ubox-photo-`
  forms as exact SD-second identities for the bound camera.
- Both dedup directions hold after file removal and metadata pruning:
  `select_unprocessed_clips` also matches the `ubox-photo-{stamp}` form, and
  `assess_photo_candidates` treats a consistent clip or photo receipt at the second as
  evidence. Completely deleted history remains a documented limit (#102).

## Delivery hold

`service_download.delivery_hold` keeps every existing rule. A verified automatic UBox
SD photo (`ubox-photo-{stamp}`, `et_utc == sd_time == stamp`, type 4) uses an
exact-second neighborhood so two proven photos at T and T+1 do not block each other;
the same second with a different or unclear identity, manual receipts, and all Ucon
±2-second window/next-poll rules still block. There is no blanket UBox exception.
Original photos keep byte-identical archive attachments; footers render only on the
per-route copy; no video header or video marking is applied.

## Verification

Offline only: synthetic inventories and type-3 vectors, real parsers, simulated relay
counterparts, temporary SQLite databases, controlled clocks and intercepted SMTP. See
[TEST_EVIDENCE.md](TEST_EVIDENCE.md) and the test index. No real identifiers,
credentials, private paths, media, hashes or raw responses appear in commits, logs or
the PR.
