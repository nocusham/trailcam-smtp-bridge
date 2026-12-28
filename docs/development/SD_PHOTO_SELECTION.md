# Offline SD photo selection and deduplication

Scope: #85.6a, based on `9f73e98f90f5699ab403566275dee575be51b7b0`. This slice is offline and synthetic-only. It does not wake a camera, read media, contact a cloud or SMTP service, advance a cursor, or change camera capabilities. It provides no hardware or production approval.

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
| `unclear_or_conflicting` | A possible identity range, invalid residual state, or contradictory identity blocks the candidate. |

Only the first status is returned by `new_photo_candidates`. None of the statuses grants permission to read an original, confirms that media is an original, or establishes a camera capability.

## Complete-inventory selection

The selector consumes and validates the entire inventory before returning anything:

1. The window follows `query_bounds()`: integer UTC seconds, `0 <= begin < end <= 0xffffffff`, with the existing six-second padded query boundaries checked before explicit-window filtering.
2. At least one page and at most 1,024 pages are required. Each page has at most 255 rows and a consistent unsigned 16-bit total. An explicit `SDPage(0, ())` is a valid empty inventory; no page, missing identities, or changing totals are incomplete.
3. Every row must be a `Recording` with actual integers, not booleans or floats. The `<IHBB` bounds are enforced for start second, length, source event, and status. The decoded type is at most `0x7f` and must equal `src_event & 0x7f`.
4. Distinct raw identities are counted before window or media-type filtering. Only fully identical repeats collapse. Reusing `Recording.key` with different decoded data invalidates the inventory. Missing identities are `incomplete`; excess identities and invalid rows are `invalid`.
5. All different rows are grouped by SD second before selection. A video, another source or status, or any second distinct row makes that second ambiguous. Other conflict-free seconds remain eligible; there is no first-hit rule.
6. A candidate must satisfy all of `length == 65535`, `event_type == 4`, `src_event == 4`, and `src_status == 1`. A high source bit therefore cannot bypass the strict rule. Results retain the original `Recording` and are sorted by SD second.

`InventoryError.reason` is fixed to `invalid` or `incomplete`, and its message contains no inventory values. A valid empty result is distinguishable from both errors.

Length alone, a preview, companion JPEG, filename, or `CAPTURE_MODE` does not prove an original. The available SD fields cannot distinguish every original from every companion or preview with identical fields. Recognizable collisions are excluded, but no new near-timestamp heuristic is invented.

## Schema-4 evidence matrix

The evidence checker uses a supplied SQLite connection, validates canonical identity with `camera_key()` and `split_camera_key()`, and requires schema version 4 with application ID 0. It only executes bound-parameter `SELECT` statements and read pragmas on `downloads`, `events`, `delivery_marks`, `media_cleanup`, and `historical_deliveries`. It does not create or migrate a database, change connection options, close the connection, or commit/rollback a caller's transaction. SQLite errors propagate and never become a free second. A `mode=ro` connection or an authorizer can enforce the read contract externally.

Rows are joined only by `itemid` within the same canonical camera key. Identical raw UIDs under different providers remain isolated. The strict `ubox-sd-(0|[1-9][0-9]*)` convention is interpreted only for a UBox key and only within the unsigned SD-time range; malformed, non-canonical, and foreign identifiers are not decoded globally.

| Source | Identity and time semantics | Lifetime and decision after cleanup |
| --- | --- | --- |
| `downloads` | `UNIQUE(camera_uid, sd_time)` is direct evidence for that SD second, independent of item ID and media kind. A clip can therefore evidence the same second as a photo. | Written after verified media storage and removed by reconciliation or metadata pruning. While present, `sd_time` is exact. A consistent download resolves its linked cloud identity; conflicting linked identities make the affected seconds unclear. |
| `events` | Ucon cloud `et_utc` is not an SD second. The UBox clip path deliberately creates `ubox-sd-{stamp}` with `et_utc == sd_time == stamp`. | Events can be compacted or deleted. Without a direct download, a Ucon identity contributes only the existing ±2-second possible range. A consistent UBox clip identity is exact; a timestamp conflict is unclear. Metadata is not needed for these decisions. |
| `delivery_marks` | `et_utc` inherits the event identity; `accepted_utc` is acceptance time, not capture time. Multiple recipients share the same camera/item identity. | Marks can survive events, downloads, and detailed receipts. Recipient rows collapse. Residual Ucon marks contribute only their derived ±2-second range; consistent UBox clip marks retain the exact named second. |
| `media_cleanup` | Contains camera and item ID, not an SD second. `removed_utc == 0` is deletion intent; a positive value records completed removal. Neither is capture time. | Cleanup can remain after media removal and can later be pruned. An arbitrary item ID alone blocks nothing. A linked download or proven UBox clip identity supplies the time; contradictory states are unclear. |
| `historical_deliveries` | Historical Ucon `et_utc` participates in the existing cloud/SD matching rules. Paths, filenames, acceptance times, and arbitrary metadata fields such as `sd_time` are not decoded as queue identities. | Detailed receipts can be retired and metadata compacted. Without a download, Ucon rows contribute only the ±2-second possible range. The current history writer is Ucon-only, so an isolated UBox-looking historical row makes its named second unclear, not exactly evidenced; linked proven UBox clip evidence can corroborate or contradict it. |

A consistent direct download suppresses only its own resolved cloud-range ambiguity; it does not erase unrelated residual identities. Across all groups, `unclear_or_conflicting` takes precedence over `already_evidenced`, which takes precedence over `no_relevant_evidence`. Resulting blocks are limited to exact affected seconds or ranges derived by the rules above, never whole cameras or unrelated seconds.

## Example decisions

Here `S` is a synthetic SD second.

| Synthetic state | Decision |
| --- | --- |
| Valid explicit empty inventory and empty queue | Valid empty selection; a supplied candidate is `no_relevant_evidence`. |
| One strict photo at `S`, exact duplicate on another page | One unchanged candidate at `S`. |
| Strict photo plus video at `S`, clean photo at `S + 1` | `S` is ambiguous; `S + 1` remains selectable. |
| Ucon mark with cloud time `S`, no download | `S-2` through `S+2` are unclear; independent seconds remain new. |
| UBox event `ubox-sd-S` with `et_utc == S` | `S` is already evidenced; adjacent seconds are not blocked by that row. |
| UBox event `ubox-sd-S` with `et_utc == S+20` | `S` is unclear; `S+20` does not become an SD identity. |
| Consistent Ucon download at `S` with cloud time `S+2` | `S` is already evidenced; the resolved identity does not also block `S+2`. |
| Arbitrary cleanup item with `removed_utc == S` | No SD-time inference and no block from that row alone. |

## Limits and next slice

Absent rows cannot reconstruct long-deleted history. Compaction can remove metadata that might have helped a manual review, so this checker intentionally uses only proven queue identities rather than guessing from JSON, names, or timestamps.

#85.6b must separately establish UBox original transfer, passive triggering, durable progress across restarts and mode changes, retry behavior, locking, and per-route deduplication before automatic intake. This slice adds no cursor, progress record, retry, lock, queue entry, cache, telemetry update, configuration, persistent photo ID, or runtime integration. Existing `unique_videos()`, `select_unprocessed_clips()`, clip IDs, ±2-second cloud matching, download paths, and schema-4 DDL remain unchanged. Ucon video-to-JPEG remains #85.7 and additional models remain #89.

Verification: [selection tests](../../tests/test_sd_photo_selection.py) and [schema-4 evidence tests](../../tests/test_sd_photo_evidence.py) use synthetic inventories, temporary database files, read-only connections, authorizers, transaction snapshots, and failing I/O doubles.
