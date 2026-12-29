# Offline SD photo selection and deduplication

Scope: #85.6a, based on `9f73e98f90f5699ab403566275dee575be51b7b0`. This slice is offline and synthetic-only. It does not wake a camera, read media, contact a cloud or SMTP service, advance a cursor, or change camera capabilities. It provides no hardware or production approval. A later update relaxed the candidate rule in step 6 below: every event code except network wake (3) is now eligible instead of PIR-only.

## Interfaces

[`sd_photo_selection.py`](../../src/trailcam_smtp_bridge/sd_photo_selection.py) provides `select_photo_candidates(pages, begin, end)`. It accepts complete `SDPage` data for one camera and an explicit half-open UTC window `[begin, end)`. Provider identity is deliberately not an input: identical inventories produce identical selections for Ucon and UBox.

[`sd_photo_evidence.py`](../../src/trailcam_smtp_bridge/sd_photo_evidence.py) provides:

- `assess_photo_candidates(db, key, candidates)`, returning one `PhotoEvidence` per unchanged `Recording` in input order;
- `new_photo_candidates(db, key, candidates)`, returning only candidates whose status is `no_relevant_evidence`.

The evidence statuses are:

| Status | Meaning |
| --- | --- |
| `no_relevant_evidence` | No exact or reasonably derived evidence blocks this candidate. This is not proof that no deleted history exists. |
| `already_evidenced` | A consistent exact SD-second identity already exists. |
| `unclear_or_conflicting` | A possible identity, invalid residual state, or contradictory identity blocks the candidate. |

Only the first status is returned by `new_photo_candidates`. None of the statuses grants permission to read an original, confirms that media is an original, or establishes a camera capability.

## Complete-inventory selection

The selector consumes and validates the entire inventory before returning anything:

1. The window follows `query_bounds()`: integer UTC seconds, `0 <= begin < end <= 0xffffffff`, with the existing six-second padded query boundaries checked before explicit-window filtering.
2. At least one page and at most 1,024 pages are required. The source is read through at most 1,025 pages, including the overflow probe. Each page has at most 255 rows, its row count may not exceed its total, and a nonzero total may not have an empty page. An explicit `SDPage(0, ())` is a valid empty inventory; no page, missing identities, or changing totals are incomplete.
3. Every row must be a `Recording` with actual integers, not booleans or floats. The `<IHBB` bounds are enforced for start second, length, source event, and status. The decoded type is at most `0x7f` and must equal `src_event & 0x7f`.
4. Page structure is checked before deduplication. Distinct raw identities are then counted before window or media-type filtering. Only fully identical repeats collapse, including repeats within row-count limits and across valid pages. Reusing `Recording.key` with different decoded data invalidates the inventory. Missing identities are `incomplete`; excess identities and invalid rows are `invalid`.
5. All different rows are grouped by SD second before selection. A video, another source or status, or any second distinct row makes that second ambiguous. Other conflict-free seconds remain eligible; there is no first-hit rule.
6. A candidate must satisfy `length == 65535` and must not be a network wake (`event_type != 3`). Every other decoded event code `0..127` is eligible, including a high source bit in `src_event` and any source status `0..255`; the wire consistency rule from step 3 still applies. Network wake remains excluded so the bridge's own P4P connections cannot trigger a delivery loop. Results retain the original `Recording` and are sorted by SD second.

`InventoryError.reason` is fixed to `invalid` or `incomplete`, and its message contains no inventory values. A valid empty result is distinguishable from both errors.

Length alone, a preview, companion JPEG, filename, or `CAPTURE_MODE` does not prove an original. The available SD fields cannot distinguish every original from every companion or preview with identical fields. Recognizable collisions are excluded, but no new near-timestamp heuristic is invented.

## Schema-4 evidence matrix

The evidence checker uses a supplied SQLite connection, validates canonical identity with `camera_key()` and `split_camera_key()`, and requires schema version 4 with application ID 0. Only the default `text_factory = str` representation is supported. Any other text factory is rejected with the fixed error `Unsupported SQLite text factory` before candidate evaluation or SQL; the connection option is never changed.

It only executes bound-parameter `SELECT` statements and read pragmas on `downloads`, `events`, `delivery_marks`, `media_cleanup`, and `historical_deliveries`. It does not create or migrate a database, change connection options, close the connection, or commit/rollback a caller's transaction. SQLite errors propagate and never become a free second. A `mode=ro` connection or an authorizer can enforce the read contract externally.

Rows are joined only by `itemid` within the same canonical camera key. Identical raw UIDs under different providers remain isolated. The strict `ubox-sd-(0|[1-9][0-9]*)` convention is interpreted only for a UBox key and only within the unsigned SD-time range. It is corroborating evidence, not sole proof of origin: the manual queue writer accepts custom IDs, including automatic-looking IDs. Numbers in other identifiers, paths, and asserted JSON fields are not decoded as times.

| Source | Identity and time semantics | Lifetime and decision after cleanup |
| --- | --- | --- |
| `downloads` | `UNIQUE(camera_uid, sd_time)` is direct evidence for that SD second, independent of item ID and media kind. Both automatic and manual UBox writers store their capture second here. | Written after verified media storage and removed by reconciliation or metadata pruning. A standalone valid download or one with consistent linked times remains exact. For arbitrary manual IDs, linked type-4 event and mark times must equal `sd_time`; a mismatch or invalid metadata makes the download and every affected residual time unclear, including different times from multiple recipients. A valid non-type-4 event without a mark creates no manual conflict or inference. |
| `events` | Ucon cloud `et_utc` is not an SD second. Automatic UBox clips use `ubox-sd-{stamp}` with `et_utc == sd_time == stamp`. Manual `video_delivery` accepts arbitrary IDs and writes the supplied capture second as type-4 `et_utc` and `downloads.sd_time`. Full manual metadata contains `source_kind == 'video_derived'` and `video_derived.clip_path`; compaction retains only `itemid`, `et_utc`, and `type`. | Without a direct download, Ucon identities contribute only the existing ±2-second possible range. A consistent automatic UBox identity remains exact. A manual-compatible residual event makes its row time unclear, not an asserted exact origin. Valid non-type-4 foreign events alone do not create a manual inference. Invalid or contradictory metadata blocks only row-supported seconds; times asserted only inside JSON are ignored. |
| `delivery_marks` | `et_utc` inherits the event identity; `accepted_utc` is acceptance time, not capture time. For manual UBox clips it is the supplied capture second, while automatic clips use their SD second. Multiple recipients share the same camera/item identity. | Marks can survive events, downloads, and detailed receipts. Recipient rows collapse. A residual UBox mark makes its recorded `et_utc` unclear as a possible manual capture second; it does not make arbitrary ID numbers into times. Consistent automatic marks remain exact. Conflicts block both the ID-derived and event/mark-derived plausible seconds. Ucon marks retain only their derived ±2-second range. |
| `media_cleanup` | Contains camera and item ID, not an SD second. `removed_utc == 0` is deletion intent; a positive value records completed removal. Neither is capture time. | An arbitrary item ID alone blocks nothing. An automatic-looking cleanup row without a download, event, or mark is unclear rather than exact because a manual custom ID can have the same form and no independent time remains. A direct download or consistent event/mark can supply exact corroboration. |
| `historical_deliveries` | Historical Ucon `et_utc` participates in the existing cloud/SD matching rules. Paths, filenames, acceptance times, and arbitrary metadata fields such as `sd_time` are not decoded as queue identities. | Detailed receipts can be retired and metadata compacted. Without a download, Ucon rows contribute only the ±2-second possible range. The current history writer is Ucon-only, so an isolated UBox-looking historical row makes its named second unclear, not exactly evidenced; linked proven UBox clip evidence can corroborate or contradict it. Arbitrary UBox historical rows do not acquire manual event semantics. |

A consistent direct download suppresses only its own resolved identity ambiguity; it does not erase unrelated residual identities. Across all groups, `unclear_or_conflicting` takes precedence over `already_evidenced`, which takes precedence over `no_relevant_evidence`. Blocks are limited to affected seconds or ranges derived by these rules, never whole cameras or unrelated seconds. Ucon ranges are expanded once into a blocked-second set, so candidate evaluation uses set membership rather than scanning every residual cloud time.

## Example decisions

Here `S` is a synthetic SD second.

| Synthetic state | Decision |
| --- | --- |
| Valid explicit empty inventory and empty queue | Valid empty selection; a supplied candidate is `no_relevant_evidence`. |
| Nonzero-total empty page, or one page whose row count exceeds its total | `incomplete` or `invalid`, respectively; no candidate is returned. |
| One strict photo at `S`, exact duplicate within row limits on another page | One unchanged candidate at `S`. |
| Strict photo plus video at `S`, clean photo at `S + 1` | `S` is ambiguous; `S + 1` remains selectable. |
| Ucon mark with cloud time `S`, no download | `S-2` through `S+2` are unclear; independent seconds remain new. |
| Consistent UBox event `ubox-sd-S` with `et_utc == S` | `S` is already evidenced; adjacent seconds are not blocked by that row. |
| UBox event `ubox-sd-S` with `et_utc == S+20` | Both `S` and `S+20` are unclear; neither is released. |
| Compacted manual type-4 event and mark with arbitrary ID and time `S` | `S` is unclear because manual origin can no longer be distinguished; independent seconds remain new. |
| Manual arbitrary-ID download at `S+30` with type-4 event and mark at `S` | Both `S` and `S+30` are unclear; `S+1` remains new. A standalone download or consistent times at `S` remain already evidenced. |
| Automatic-looking cleanup ID without event, mark, or download | Its named second is unclear, not exactly evidenced. |
| Arbitrary cleanup item with `removed_utc == S` | No SD-time inference and no block from that row alone. |
| Connection with `text_factory = bytes` | Fixed `Unsupported SQLite text factory` error before SQL; no candidate decision. |

## Review regression evidence

The regression tests were first run against `25db43542724967d18acaee24bf7dc4976fbdcfb` and produced 18 failures across 12 test methods. The corrected behavior is:

| Reproduced problem | Corrected result |
| --- | --- |
| Default and custom manual clip IDs returned `no_relevant_evidence` for `S` after metadata pruning | The remaining compacted event and mark keep `S` unclear and out of `new_photo_candidates()`. |
| Manual ID `ubox-sd-{S+30}` released `S` and blocked only `S+30` | Both plausible seconds are unclear; independent seconds remain new. |
| Nonzero empty pages and excess page rows returned a photo; a 5,000-page source was fully consumed | The page cases fail closed and the source stops after 1,025 reads including the overflow probe. |
| `text_factory = bytes` made every automatic residual second appear new | The unsupported representation fails with a fixed error before SQL; standard text behavior and transaction state are unchanged. |
| Every Ucon candidate scanned all unclear cloud times | At 1,000, 4,000, and 8,000 separated residuals, counting sets verify no per-candidate residual iteration and at most five set lookups per candidate, without wall-clock assertions. |
| Manual arbitrary-ID download at `S+30` ignored retained type-4 event and mark times at `S` | The download and all affected residual times are unclear. Standalone downloads and consistent event/mark times remain exact; valid non-type-4 events alone create no manual inference. |

A follow-up run against `c2a7bb1aad305b02f0ec6ee90ec596c24a944c70` produced 10 failures across the prescribed method and its new variants. The first assertion returned `[no_relevant_evidence, no_relevant_evidence, already_evidenced]` instead of `[unclear_or_conflicting, no_relevant_evidence, unclear_or_conflicting]`. After the correction, the prescribed method, default/custom ID variants, recipient conflicts, metadata cases, provider/camera isolation, and read-only reopen checks all pass.

## Limits and next slice

Absent rows cannot reconstruct long-deleted history. Once all time-bearing event, mark, and download rows are gone, an arbitrary or default-looking manual ID and an arbitrary cleanup row cannot recover the manual capture second. Names, paths, removed timestamps, and freely asserted JSON fields are deliberately not used to fill that gap. An isolated arbitrary cleanup row therefore blocks nothing, and complete deletion provides no guarantee about older history. An isolated arbitrary-ID residual mark still blocks only its recorded event time as unclear; an automatic-looking cleanup row without corroboration blocks only its named second as unclear.

Compaction can also make manual and automatic origins indistinguishable. The checker reports `unclear_or_conflicting` instead of claiming an exact origin when consistent time fields do not prove one. These remaining limits must be considered in #85.6b rather than hidden by a new heuristic.

#85.6b must separately establish UBox original transfer, passive triggering, durable progress across restarts and mode changes, retry behavior, locking, and per-route deduplication before automatic intake. This slice adds no cursor, progress record, retry, lock, queue entry, cache, telemetry update, configuration, persistent photo ID, or runtime integration. Existing `unique_videos()`, `select_unprocessed_clips()`, clip IDs, ±2-second cloud matching, download paths, and schema-4 DDL remain unchanged. Ucon video-to-JPEG remains #85.7 and additional models remain #89.

Verification: [selection tests](../../tests/test_sd_photo_selection.py), [schema-4 evidence tests](../../tests/test_sd_photo_evidence.py), and [review regressions](../../tests/test_sd_photo_regressions.py) use synthetic inventories, temporary database files, real queue retention functions with simulated SMTP, read-only connections, authorizers, transaction snapshots, counting sets, and failing I/O doubles.
