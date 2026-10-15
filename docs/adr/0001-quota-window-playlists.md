# Global quota-window playlists

Status: accepted

Quota exhaustion seals the current private playlist and returns its uninserted
references to a global FIFO backlog; later batches may mix source threads and
must never resume the sealed playlist. This is a deliberately hard-to-reverse
identity decision: preserving a playlist's title, provenance, and immutable
remote contents is safer than treating a quota pause as permission to append
new material to a partially completed playlist.
