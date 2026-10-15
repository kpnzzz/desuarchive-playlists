# Desuarchive playlist context

This context names the user-owned archive references and the private YouTube
playlists that preserve them across quota windows.

## Language

**Source manifest**:
The immutable, user-approved extraction of one manually opened archive thread.
_Avoid_: scrape, crawl, playlist.

**Backlog reference**:
One ordered relationship between a source-manifest video and the global set of
videos waiting for a future quota window.
_Avoid_: queue item, thread playlist item.

**Usable reference**:
A backlog reference whose video has been observed as insertable by the
project's validation rules.
_Avoid_: playable, guaranteed available.

**Quota batch**:
A bounded group of usable references assigned to one private playlist during
one configured quota window.
_Avoid_: thread playlist, run chunk.

**Batch playlist**:
The private YouTube playlist belonging to one quota batch.
_Avoid_: source playlist, permanent queue.

**Sealed playlist**:
A batch playlist that will never receive another insertion after an
authoritative quota boundary or equivalent policy rule.
_Avoid_: paused playlist, closed thread.

**Provenance**:
The source-manifest and thread identity attached to an inserted video in a
batch, including the exact remote playlist ID.
_Avoid_: ownership, playlist identity.

**Standing automation policy**:
The explicitly approved, channel-bound rules for private quota batches,
ordering, deduplication, timezone, and sealing.
_Avoid_: one-off plan, manifest approval.
