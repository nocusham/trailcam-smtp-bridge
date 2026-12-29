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
No hidden JSON state, side files, foreign provider keys or negative times are
introduced. Durable per-second dedup lives in the existing evidence tables
(`downloads`, `events`, `delivery_marks`, `media_cleanup`, `historical_deliveries`)
via `sd_photo_evidence.assess_photo_candidates`.

**Mode isolation (correction #1).** Photo due-ness and video due-ness use separate
columns: `pending_active_utc` is the photo flag, `more_clips` is the video flag.
`sync_ubox_activity` sets **both flags independently** on genuinely new activity (the
hint alone cannot distinguish photo from video work). New activity reaches the
configured mode even when the other mode still has open work; each mode clears only
its own flag on completion. The scan window always starts at
`max(start_utc, capture_cutoff)` — `last_scan_utc` never excludes potentially open
work — so a mode switch cannot move the window past the other mode's unprocessed
seconds. The 30 s minimum session gap (`last_session_utc`, `next_due`) remains
camera-wide.

**Legacy state compatibility (round 2 #1, error-retry path round 3 #1).** Rows
written before the mode separation carry `pending_active_utc` with `more_clips=0`
(the old shared hint). `ubox_due` keeps two legacy paths. The first wakes video
when a pending hint is newer than the baseline (`pending > COALESCE(baseline,0)`)
so existing installations keep draining after the update. The second covers error
retries: the old code let an own-session echo raise the baseline above the pending
hint during the error backoff, so a failed video job with `failures>0` and a reason
other than `empty_scan`/`local_close_uncertain` must still wake at `next_due`.
Photo handoff and recheck states produced by the new code always have `failures=0`,
so they never wake video through either legacy path. New photo failures use the
explicit, documented `photo_` reason prefix and are excluded from the legacy video
error path; unqualified transport and decode reasons remain valid for genuine
schema-4 video retries. The upgrade and rollback paths were verified against real
schema-4 queues created by the base commit in separate processes, including an
echo-raised generic `relay_timeout` that waited until `next_due` and then delivered
exactly one clip through the SMTP stub.

| Transition | Photo due (`pending_active_utc`) | Video due (`more_clips`) | Window | Isolation |
| --- | --- | --- | --- | --- |
| Idle, first valid hint | none (baseline set) | none | none | no wake |
| Unchanged/older/invalid hint | none | none | none | no wake |
| Implausible future hint (`> now+300 s`) | ignored, baseline not poisoned | ignored | none | no wake |
| New hint (no work pending) | set = hint | set = 1 | full: `[max(start,cutoff), now+60)` | both flags set; configured mode wakes |
| New hint while work pending | genuine newer hint moves the anchor monotonically; ambiguous hint preserves it | set = 1; the same current anchor is used | full window covers all open seconds | own echoes inside the grace cannot move the anchor |
| Photo session, candidates remain | kept | set if unprocessed clips found | full | one original per session, oldest first |
| Photo session, no photo work, clips pending | kept for bounded recheck | set = 1 | full | clip backlog neither marks the scan productive nor suppresses the recheck (round 3 #2); clip flag preserved for video |
| Photo session, empty photo inventory | kept for bounded recheck | cleared | full | recheck anchored to hint |
| Video session, clips remain | set if unprocessed photos found | kept = 1 | full | one clip per session |
| Video session, no clip work, photos pending | set | kept for bounded recheck | full | photo backlog neither marks the scan productive nor suppresses the recheck (round 3 #2); photo flag preserved |
| Video session, empty clip inventory | cleared | kept for bounded recheck | full | recheck anchored to hint |
| Photo → video mid-series | preserved (video does not clear it) | video sets/clears own flag | full | open photo work survives the interlude |
| Video → photo mid-series | photo sets/clears own flag | preserved (photo does not clear it) | full | open clip series does not wake photo |
| disabled → active | rows preserved | rows preserved | from `start_utc` | other cameras unaffected |
| explicit → unset | legacy due work only | legacy due work only | legacy window | no silent photo↔video switch |
| crash / restart | persisted row + evidence | persisted row + evidence | full re-scan | evidence-deduped resume, no double commit |

### Timing reproduction and required restart state (round 4)

The four unchanged regression tests in `tests/test_ubox_photo_timing.py` fail on head
`49aa247ead7a41a95b15ca4913651957d297e9d2` (4 tests, 4 failures). The faulty
transitions and the states required after a restart are:

| Finding | Faulty transition | Required durable state after restart |
| --- | --- | --- |
| Follow-up between listing and close | `_complete` / `_complete_photo` advance the activity baseline to `closed` before `_apply_hint` evaluates the refresh hint, so a capture reported at T+63 after a T+60 listing and T+66 close is treated as already covered. | The listing must not prove coverage through close. The T+63 hint and the due work for the selected mode must survive restart; applying the same hint again must be idempotent and must not duplicate or erase work. |
| Video recheck with stale photo backlog | The shared `pending_active_utc` anchor remains at the old photo T+9 when a new video hint T+1010 arrives. The video recheck therefore uses T+9 and expires before the new clip becomes visible. | Photo work at T+9 and the video recheck anchored at T+1010 must coexist. The video deadline remains T+1190 across restart and own sessions; the photo backlog remains available for a later mode switch. |
| Failed photo retry in video mode | The shared failure counter and reason make a new photo transport failure indistinguishable from a legacy video retry, so `ubox_due` wakes an extra video session at `next_due`. | The failure's mode, its backoff and the open photo work must survive restart. Video and unset modes must not wake for this photo failure, while genuine legacy video failures retain their existing retry behavior. |

**Resolution (round 4).** When no mode has open work, `_complete` and
`_complete_photo` advance the baseline only to the listing-derived `opened - 2`,
not to `closed`. A refresh hint therefore remains new even when it arrived between
listing and close; a failed refresh cannot hide a later report of that capture.
Ambiguous hints preserve an existing anchor with `COALESCE`, while a genuinely
newer hint advances it monotonically with `MAX`. This gives the current recheck the
current hint without allowing own-session echoes to extend its 180 s deadline.
Full-window scans and durable evidence preserve the other mode's backlog.

New photo failures store `photo_` plus the validated existing failure reason (for
example `photo_relay_timeout`) in `ubox_intake.reason`. This is an explicit mode
contract in the existing schema-4 text column, not packed JSON, a bit encoding or a
side file. `ubox_due` excludes that prefix only from its legacy error-retry path;
new video failures and old schema-4 rows keep their unqualified reasons. The shared
counter, `next_due`, open hint and mode-qualified reason persist across restart.
Schema 4 can represent the reproduced states unambiguously, so no schema migration,
queue rebuild, backup/restore format change or rollback change is needed.

### Completion consistency and identical hints (round 5)

The eight tests in `tests/test_ubox_completion.py` reproduce two further boundary
errors on `e326fa39f05d54f834b91af6b531f982505dbb8b`: four failures and four green
controls. The appendix's missing comma in `self.same_hint(False 58)` was corrected
to `self.same_hint(False, 58)` before the run; no assertion was changed.

| Finding | Faulty transition | Required behavior |
| --- | --- | --- |
| Follow-up after an initially empty scan | `last_session_utc` already belongs to the productive session, but `reason='empty_scan'` still belongs to the previous one. `refresh_now` applies hint 183 through `on_devices` before completion and absorbs it using that stale reason; completion then preserves the raised baseline and clears the flags. | Refresh must not apply the completing camera's hint against mixed session states. The hint must be evaluated once after completion and remain due across restart, whether refresh succeeds or fails. |
| Identical hint after proven processing | With recording and hint 59 at open 60, completion stores baseline 58 and clears the flags. The post-refresh evaluation of the same hint 59 sets both flags again, causing three sessions instead of one. | Activity known before listing must be distinguished from activity first reported later. An identical hint must not be reactivated after its exact second was processed; a different or later hint must remain due. |

**Resolution (round 5).** `refresh_now(defer_activity_for=key)` passes the completing
camera key to `on_devices`. The service skips only that camera's `sync_ubox_activity`
call; device selection, observations, telemetry/history and every other camera's hint
processing continue. `_complete` and `_complete_photo` apply the returned hint only
after their consistent completion transaction. No refresh is disabled and no write
transaction is held during network access.

For the identical-hint boundary, `covered` is `stamp` only when no work remains and
`stamp == pending`, where `pending` is the hint known before listing and preserved by
the deferred refresh. The baseline is `max(opened - 2, covered)`. It therefore never
jumps to `closed`, the latest refresh value or an arbitrary media timestamp. A newer
media second does not cover an older unprocessed hint, and a follow-up reported during
transfer remains due. This refines the round-4 baseline rule without changing schema
4, the session gap, recheck bounds or mode-specific failure handling.

### Self-activity and session gap

- At least 30 s between sessions (`last_session_utc`), reserved before network I/O and
  preserved across crashes.
- The self-activity grace is **dynamic**: after an unproductive session (no new work
  found, `reason='empty_scan'`) the grace is 120 s and in-grace hints are absorbed
  into the baseline as likely own-session echoes. After a productive session the
  grace is 30 s, but in-grace hints are **not** silently absorbed: they set the mode
  flags so a bounded recheck can distinguish a genuine follow-up capture from an
  echo. This prevents genuine near-session activity from disappearing into the
  baseline while still bounding echo-driven wake loops.
- Ambiguous hints inside the grace preserve an existing anchor. A genuinely newer
  hint outside the grace advances it monotonically, which prevents an old backlog
  in the other mode from expiring the current recheck. Own-session echoes inside
  either grace period cannot move the anchor or extend the window. A post-session
  refresh is best effort; a refresh failure never re-triggers
  stored work. **Post-refresh hints go through the same `_apply_hint` path as poll
  hints** (round 3 #2): the same future tolerance (`FUTURE_TOLERANCE_S = 300 s`),
  the same grace-period logic, and the same flag-setting behavior apply on both
  paths. For the camera currently completing a session, the poll-side call is
  deferred until after completion (round 5), preventing a stale `empty_scan` reason
  from absorbing a productive session's follow-up. Telemetry and other cameras are
  not deferred. A refresh hint outside the grace sets the mode flags like a poll hint
  would; it is never folded directly into the baseline, which would silently drop
  genuine new activity reported only by the refresh.

### Bounded recheck for ambiguous activity and delayed visibility (round 2 #3, round 3 #2)

- When a session finds **no new work in the selected mode** (unproductive: nothing
  processed and nothing left *for that mode*), the hint may reflect delayed SD
  visibility or an ambiguous activity signal. A recheck is scheduled after
  `RECHECK_DELAY_S = 120 s`, whether the inventory is completely empty or holds only
  already-processed rows or rows belonging only to the other mode.
- **The other mode's backlog is never used as evidence of a productive scan and
  never suppresses the recheck** (round 3 #2). Unproductiveness is judged solely by
  the selected mode: a photo session that finds only clip rows is unproductive for
  photo mode and gets a bounded recheck; the clip flag is still handed off for
  video. Symmetrically for video sessions finding only photo rows.
- The recheck window is anchored to the current genuine hint timestamp in
  `pending_active_utc` and expires after `MAX_RECHECK_WINDOW_S = 180 s`. Ambiguous
  hints and own sessions preserve the anchor, so the end is fixed and restart-safe
  (persisted in `ubox_intake`). A genuinely newer hint moves it monotonically rather
  than leaving the current recheck anchored to an old backlog in the other mode.
- Once the window expires, the flag is cleared and the baseline starts at the
  listing-derived `opened - 2`. It may advance further only to a second that was both
  the pre-listing hint and the actually processed second (round 5), never to the
  session close or an arbitrary refresh/media timestamp. A capture that becomes
  visible only after the window expired is found on the next genuinely new hint;
  this remainder is a documented limit.
- There are no periodic idle SD scans: a session runs only when a due flag is set.

### Per-candidate failure bounding (correction #4)

- Permanent candidate errors (identity conflict, invalid structure, not-an-original,
  checksum mismatch) are recorded per candidate in the existing `download_retries`
  table (keyed by `camera_uid`, `itemid = ubox-photo-{stamp}`), with reason
  `download_identity` / `download_invalid` / `not_original` / `download_checksum`.
- After `MAX_PHOTO_ATTEMPTS = 3` permanent failures the candidate's second is excluded
  from `new_photo_candidates` (`_exhausted_photo_seconds`), so the series drains to
  the next eligible second instead of retrying one bad candidate forever. The budget
  is persisted and survives restarts.
- Permanent candidate errors do **not** apply the growing camera-level backoff; the
  next session is scheduled after the minimum 30 s gap so other candidates are
  reached quickly. Transient transport errors (timeout, unavailable, incomplete) and
  local storage problems keep the camera-level backoff and health alerts. New photo
  failures carry the explicit `photo_` reason prefix, so their backoff does not wake
  video or unset mode through the legacy video retry path.
- The one-original-per-camera-cycle limit is unchanged.

## Reader grant and session close (correction #5)

- `UBoxReader.pages()` grants exactly one retrieval permission per successful listing,
  tracked by an internal `_read_grant` flag. Both `clip()` and `photo()` consume the
  shared grant **before any validation** via `_consume_grant()`, so a failed validation
  of either type prevents any further retrieval from the same listing.
- A new `pages()` attempt invalidates any earlier grant at its start, even when the
  attempt fails. `close()` also clears the grant. A missing `camera_zone` consumes the
  photo grant (refused with `Reason.UNAVAILABLE`) so no clip can follow from the same
  listing.
- **Uncertain local close (round 2 #4, provider-wide since round 3 #3):** a missing
  remote `CLOSE_REPLY` is harmless (the local socket is closed). An `OSError` from
  the local UDP `close()` leaves the port state uncertain; `close()` then raises
  `CameraError(Stage.CLOSE, Reason.UNAVAILABLE)` and sets
  `evidence.local_close_uncertain`. The worker sets a **process-wide** block
  (`_close_uncertain`) that prevents every further relay opening in the same worker
  run — for all cameras and **all providers**, not just the affected one — because
a new session could collide with the old binding. The block is checked centrally in
  the worker's per-camera dispatch (`trailcam_service.download`) before any relay
  reservation, discovery, or opening, so a UBox uncertain close also stops Ucon
  `DL04Reader.open()` and `discover_relays()` in the same run (round 3 #3). A blocked
  retrieval consumes no retry attempt and returns no failure; verified local
  deliveries continue. The documented resume path is a **restart**: process exit
  releases all sockets, so a fresh run starts from a known-clean local state. The
  per-camera marker `reason='local_close_uncertain'` keeps the event visible in the
  queue, applies only the normal session gap (no manual SQL change is ever needed),
  and is cleared by the next successful session.

## Strict offer and metadata validation (corrections #3 and #6)

- `parse_photo_offer` mirrors `dl04_original.OriginalBlocks` before command 262:
  reserved zero bytes, exact `len(body) == 28 + name_length`, `1 <= name_length <= 128`,
  size and digest bounds, the documented short/long original name form
  (`dl04_original._NAME.fullmatch`) and a valid `YYYYMMDD_HHMMSS` local-second prefix.
  Reserved-field violations, trailing junk and non-original name forms (e.g.
  `_preview.jpg`) are refused before any data request — no publication, no capability
  confirmation, no delivery.
- `is_ubox_sd_photo` requires exact JSON integer types for `type` and `et_utc`
  (floats such as `4.0` are rejected), and the complete absence of `source_kind` and
  `video_derived` keys (an explicit `source_kind: null` is rejected). A row claiming
  the `ubox-photo-` identity form that fails strict validation is blocked in both
  `service_download.delivery_hold` (`'ambiguous'`) and `queue_smtp.prepare`
  (`DeliveryError`); there is no fallback to the general original check.
- **Free manual clip IDs (round 2 #5):** the strict photo identity check applies
  only to rows that are **not** already proven video-derived. A manually imported
  clip keeps its free choice of itemid — including an `ubox-photo-` prefix — because
  its `source_kind='video_derived'` origin evidence routes it through the video path
  in both `delivery_hold` and `queue_smtp.prepare`. Contradictory photo metadata
  (float types, explicit null source fields, missing video origin) stays blocked.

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

The unchanged [four timing regressions](../../tests/test_ubox_photo_timing.py)
produced 4 failures on `49aa247` and pass after the correction. The separate
[timing controls](../../tests/test_ubox_photo_timing_controls.py) add 10 passing
cases for both T+62 control runs, duplicate hints and restart, failed refreshes,
both cross-mode backlog directions, a permanently missing clip, photo backoff in
video/unset mode and legacy video delivery. Existing empty-card, video-recheck and
echo-chain tests continue to prove bounded self-activity.

The [completion regressions](../../tests/test_ubox_completion.py) started with four
failures and four controls passing on `e326fa3` and now pass all eight. Ten separate
[completion controls](../../tests/test_ubox_completion_controls.py) cover T+60,
refresh timeout with an identical hint, refresh-only restart state and telemetry,
two-route delivery in both modes, two-camera refresh behavior, and proof that a newer
media timestamp cannot cover an older unprocessed hint.

Offline only: synthetic inventories and type-3 vectors, real parsers, simulated relay
counterparts, temporary SQLite databases, controlled clocks and intercepted SMTP. See
[TEST_EVIDENCE.md](TEST_EVIDENCE.md) and the test index. No real identifiers,
credentials, private paths, media, hashes or raw responses appear in commits, logs or
the PR.
