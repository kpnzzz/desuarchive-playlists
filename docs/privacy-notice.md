# YouTube API privacy notice

The local companion uses YouTube API Services with the narrow
`youtube.readonly` scope to discover channels owned by the authorized Google
identity and validate requested video IDs. OAuth credentials are stored only
in the operating system keyring. Selected channel metadata, validation
outcomes, and quota/read audit records are stored in the private local SQLite
state. The read-only grant cannot create or modify playlists; the separate
opt-in writer requires the exact `youtube.force-ssl` profile.

The companion displays the target channel, backlog status, and private
playlist visibility. Manual writes require an exact approval. In unattended
mode, the user explicitly enables a previously approved standing policy for
the confirmed channel. That opt-in authorizes the worker to validate captured
video IDs, create private `/bleep/ <MMDDYYHHMM>` playlists, and add videos
under the policy's quota and retry rules. Manually triggered Firefox captures
are kept in a private inbox alongside the companion's local SQLite state.
The SQLite database also keeps the thread inventory and successful video
addition history. Removing items on YouTube leaves the local history intact.
The password-protected loopback dashboard displays status and can pause the
worker.
Quota exhaustion seals a playlist and does not append later backlog references
to it. Local deletion does not revoke Google's grant; use the explicit revoke
command for that action.

- [Google Privacy Policy](https://policies.google.com/privacy)
- [Google account security and connected-app permissions](https://myaccount.google.com/permissions)
- [YouTube API Services terms](https://developers.google.com/youtube/terms/api-services-terms-of-service)
