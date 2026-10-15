# YouTube API privacy notice

The local companion uses YouTube API Services with the narrow
`youtube.readonly` scope to discover channels owned by the authorized Google
identity and validate requested video IDs. OAuth credentials are stored only
in the operating system keyring. Selected channel metadata, validation
outcomes, and quota/read audit records are stored in the private local SQLite
state. The read-only grant cannot create or modify playlists; the separate
opt-in writer requires the exact `youtube.force-ssl` profile.

The companion displays the target channel, global backlog status, provenance,
and planned private quota-window playlist visibility. Before any playlist
write, it must display the channel, frozen `/bleep/ <MMDDYYHHMM>` title, quota
policy, and exact standing-policy fingerprint and receive express approval.
Quota exhaustion seals a playlist and does not append later backlog references
to it. Local deletion does not revoke Google's grant; use the explicit revoke
command for that action.

- [Google Privacy Policy](https://policies.google.com/privacy)
- [Google account security and connected-app permissions](https://myaccount.google.com/permissions)
- [YouTube API Services terms](https://developers.google.com/youtube/terms/api-services-terms-of-service)
