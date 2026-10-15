# Slice 5 YouTube OAuth and validation research

Checked: 2026-09-15. Scope: desktop OAuth, channel identity, credential
lifecycle, and read-only video validation only. Slice 5 must not create or
modify playlists. Sources below are first-party Google and YouTube material.

## Recommended design

- Register a Google OAuth client of type **Desktop app**, enable YouTube Data
  API v3 in the same user-owned Cloud project, and use the installed-application
  authorization-code flow. Open the authorization URL in the system browser;
  embedded user-agents are prohibited. Listen only on a randomly allocated
  loopback port and use a literal redirect such as
  `http://127.0.0.1:<port>` (or `[::1]`), not the retired copy/paste OOB flow.
  Google calls loopback the recommended desktop mechanism and explicitly says
  installed apps must use the system browser and a local redirect.
  ([desktop flow](https://developers.google.com/identity/protocols/oauth2/native-app),
  [OAuth policy](https://developers.google.com/identity/protocols/oauth2/policies))
- Use PKCE with `S256`, a fresh verifier for every authorization, and verify a
  unique, non-guessable `state` value. Google strongly recommends PKCE for
  desktop clients. The supported Python path remains `google-auth` plus
  `google-auth-oauthlib`: `InstalledAppFlow.run_local_server()` implements the
  local callback, requests offline access, and auto-generates a PKCE verifier;
  PKCE has been enabled by default since `google-auth-oauthlib` 1.0.0; the
  current official changelog lists 1.4.1 (2026-08-21). Pin a current release
  rather than depending on that historical minimum. The
  library deliberately does **not** provide credential storage.
  ([OAuth security practices](https://developers.google.com/identity/protocols/oauth2/resources/best-practices),
  [`InstalledAppFlow` reference](https://googleapis.dev/python/google-auth-oauthlib/latest/reference/google_auth_oauthlib.flow.html),
  [official changelog](https://github.com/googleapis/google-cloud-python/blob/main/packages/google-auth-oauthlib/CHANGELOG.md),
  [Python OAuth guidance](https://github.com/googleapis/google-api-python-client/blob/main/docs/oauth.md))
- Store tokens in an OS-backed secret store. This is stronger than a filesystem
  permission check and matches Google's requirement to encrypt tokens at rest.
  A plaintext `0600` fallback file is therefore not an acceptable fallback
  under the current policy; either fail closed when no keyring is available or
  encrypt the fallback with a key held separately. Never log tokens or place
  access tokens in ordinary API request URLs. Store only non-secret
  account/channel metadata in SQLite.
  ([OAuth policy](https://developers.google.com/identity/protocols/oauth2/policies),
  [security practices](https://developers.google.com/identity/protocols/oauth2/resources/best-practices))
- Keep the downloaded desktop-client configuration outside the repository.
  YouTube prohibits embedding API credentials in open-source projects and
  requires one dedicated API project per API client. For this single deployment,
  use the user's dedicated project rather than shipping shared credentials.
  ([YouTube credential policy](https://developers.google.com/youtube/terms/developer-policies#d-accessing-youtube-api-services))

## Scopes and authorization timing

The minimum scope depends on the phase:

| Operation | Minimum relevant authorization |
| --- | --- |
| `channels.list(part=snippet, mine=true)` | OAuth is required; `youtube.readonly` is the narrow read scope used by Google's own `mine=true` sample. |
| `videos.list(part=id,status, id=...)` | Public-video lookup does not require user OAuth (a project API key suffices). Supplying the authorized user's credential can additionally expose videos that credential is allowed to see. |
| Future `playlists.insert` and `playlistItems.insert` | Both method references accept `youtube.force-ssl`, `youtube`, or partner scope. For a non-partner playlist tool, `youtube.force-ssl` is Google's documented scope for adding a video to a playlist; do not request partner or upload scopes. |

Sources: [channel method](https://developers.google.com/youtube/v3/docs/channels/list),
[Google `mine=true` read-only sample](https://developers.google.com/youtube/v3/docs/playlistItems/list),
[video method](https://developers.google.com/youtube/v3/docs/videos/list),
[playlist creation](https://developers.google.com/youtube/v3/docs/playlists/insert),
[playlist insertion](https://developers.google.com/youtube/v3/docs/playlistItems/insert), and
[scope registry](https://developers.google.com/identity/protocols/oauth2/scopes).

For this slice the choice is constrained by YouTube policy: request only
`youtube.readonly`. YouTube forbids requesting a write scope before the client
actually implements the write feature, and its installed-app guide says
incremental authorization is not supported for installed apps. When Slice 6
implements playlist writing, explicitly revoke/replace the read-only grant and
run a new authorization for only `youtube.force-ssl`; then repeat channel
confirmation, regenerate the review, and require a fresh approval. Check the
scope actually granted and disable dependent functionality when it is absent.
([YouTube scope-timing policy](https://developers.google.com/youtube/terms/developer-policies#d-accessing-youtube-api-services),
[YouTube installed-app guide](https://developers.google.com/youtube/v3/guides/auth/installed-apps))

## Consent-screen status and refresh-token lifecycle

- A personal-use app used by fewer than 100 people personally known to the
  developer is not required to complete OAuth verification, but all API and
  user-data policies still apply. Users may see the unverified-app interstitial,
  and an unverified sensitive-scope project is subject to a lifetime 100-new-user
  cap. ([verification exception](https://support.google.com/cloud/answer/13464323),
  [app audience](https://support.google.com/cloud/answer/15549945))
- Under Google's policy definition a personal-use app is not a “production
  app,” even if its Cloud Console publishing status is **In production**.
  Therefore the OAuth policy's public-homepage requirement for production apps
  does not attach on that basis. YouTube's separate privacy-notice duties still
  apply.
- Do not leave the real personal installation in **Testing**: test users'
  authorizations, including offline refresh tokens for YouTube scopes, expire
  after seven days. For durable personal use, publish the External project **In
  production** while retaining the personal-use/unverified limitation; expect
  the warning rather than weekly reauthorization. Use a separate Testing
  project if a distinct test deployment is later needed.
  ([app audience](https://support.google.com/cloud/answer/15549945),
  [OAuth deployment-tier policy](https://developers.google.com/identity/protocols/oauth2/policies))
- Treat every refresh as fallible. A refresh token can stop working after user
  revocation, six months without use, time-based access expiry, administrative
  restriction, or token-count eviction. Google currently limits one account to
  100 live refresh tokens per OAuth client ID and silently invalidates the oldest
  when exceeded. On `invalid_grant`, discard the unusable local credential and
  require an explicit reauthorization; do not loop or repeatedly mint tokens.
  ([refresh-token expiration](https://developers.google.com/identity/protocols/oauth2#expiration))

## Channel identity and selection

Call `channels.list(part=id,snippet, mine=true)` after authorization. It costs
one unit and returns channels owned by the authenticated YouTube identity. A
Google Account can manage many channels, including Brand Account channels, but
YouTube and older third-party integrations use one active/default channel at a
time. Consequently, OAuth account selection alone is not a safe target-channel
choice: show the returned channel ID, title, and thumbnail, make the user
confirm it, and persist the immutable channel ID as non-secret metadata. If the
result is empty, stop and explain that the selected identity has no YouTube
channel; playlist creation requires one. If the expected Brand Account is not
returned, have the user switch/default the intended channel and reauthorize
instead of guessing. A user delegated access only through YouTube Studio channel
permissions cannot manage that channel through YouTube APIs, so this is not a
recoverable alternative to authorizing an owner/Brand Account manager identity.
([`channels.list`](https://developers.google.com/youtube/v3/docs/channels/list),
[switching channels](https://support.google.com/youtube/answer/3046356),
[third-party/default-channel behavior](https://support.google.com/youtube/answer/3046478),
[channel requirement](https://support.google.com/youtube/answer/1646861),
[channel-permissions limitations](https://support.google.com/youtube/answer/9367690))

YouTube policy also requires every authorized request to be associated visibly
with the correct channel. Therefore a new or changed channel selection must be
shown in review and invalidate the existing manifest-only approval, as the
current implementation plan already anticipates.
([YouTube Developer Policies](https://developers.google.com/youtube/terms/developer-policies))

## Batched video validation

- Use `videos.list(part=id,status, id=<comma-separated IDs>)`; one call costs one
  quota unit, including an invalid request. Keep the input-to-response mapping
  by video ID rather than response position. `maxResults` is not supported with
  the `id` filter.
- Batch conservatively at **50 IDs per request**, the established YouTube client
  convention. Important documentation caveat: the current method page documents
  comma-separated IDs but does not state a numeric limit for that `id`
  parameter; its displayed `1..50` constraint belongs to `maxResults`, which the
  same page says is inapplicable to `id`. Preserve the batch size as a named,
  tested configuration rather than misrepresenting it as a current explicit
  contract.
- Accept a video only when its ID is present in `items` and, when `status` is
  returned, it is not `private` and has a usable upload state. Treat every
  requested ID absent from `items` as generically **unavailable**. The official
  reference defines `private` and an upload status including `deleted`, and
  documents `videoNotFound`, but does not promise that a missing ID can be
  classified reliably as invalid, deleted, private, region-blocked, or otherwise
  inaccessible. Do not invent a more specific reason; retain the original ID
  and report the observed outcome. Revalidate immediately before the later
  insertion, because availability can change.

Sources: [`videos.list`](https://developers.google.com/youtube/v3/docs/videos/list),
[`video` status fields](https://developers.google.com/youtube/v3/docs/videos), and
[quota overview](https://developers.google.com/youtube/v3/getting-started#quota).

For the current 185-video manifest, conservative 50-ID batching requires four
`videos.list` calls (four units), plus one `channels.list` call (one unit). This
five-unit Slice 5 validation cost is separate from the later write estimate.

## Revocation, deletion, and local-tool policy duties

Provide separate, explicit commands for:

- **revoke**: POST the token to `https://oauth2.googleapis.com/revoke`, then
  delete every local access/refresh token and OAuth-derived authorized data;
- **delete local credentials/data**: remove local secrets and clearly explain
  that this alone does not revoke Google access or delete anything on YouTube;
- **reauthorize**: only after an expired, invalid, revoked, or intentionally
  expanded grant.

Google notes that project-level revocation invalidates grants for all clients in
that project. YouTube requires an easy revocation path, immediate programmatic
revocation when the user invokes it, and deletion of consent-derived authorized
data as soon as possible (within seven days). Its policies also require an
accessible privacy notice that says the client uses YouTube API Services,
explains accessed/stored data, links Google's Privacy Policy and security
permissions page, identifies the target channel and visibility, and obtains
express consent before later writes. Personal/single-user status waives neither
these duties nor the 30-day refresh-or-delete rules for stored API data.
([Google token revocation](https://developers.google.com/identity/protocols/oauth2/native-app#tokenrevoke),
[YouTube Developer Policies](https://developers.google.com/youtube/terms/developer-policies))

## Slice 5 acceptance implications

Slice 5 should be considered complete only when the desktop/PKCE flow and
seven-day-vs-durable consent behavior are exercised against a user-owned Cloud
project; the confirmed channel identity is persisted and forces a fresh review;
tokens are encrypted outside SQLite; missing/private/unusable IDs are skipped
without overclaiming a reason; refresh failure, local deletion, and Google
revocation are distinct and tested; and no playlist endpoint is called.
