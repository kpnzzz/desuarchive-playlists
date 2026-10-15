import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from desuarchive_playlists.oauth import (
    DesktopOAuth,
    KeyringUnavailableError,
    OAuthConfigurationError,
    ReauthorizationRequired,
    TokenStore,
)
from desuarchive_playlists.storage import ManifestStore, StorageError
from desuarchive_playlists.youtube import (
    APPROVAL_SCOPE_CHANNEL_BOUND,
    AuthorizedYouTubeClient,
    ChannelCandidate,
    MAX_VIDEO_IDS_PER_REQUEST,
    VideoValidation,
    YOUTUBE_READONLY_SCOPE,
    YOUTUBE_WRITE_SCOPE,
    YouTubeAllowlistError,
    YouTubeReadService,
    build_channel_review,
    channel_review_fingerprint,
    validate_video_response,
)
from tests.test_storage import make_manifest


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("fake HTTP failure")

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, channel_payload=None, video_payloads=None):
        self.channel_payload = channel_payload or {"items": []}
        self.video_payloads = list(video_payloads or [])
        self.get_calls = []
        self.post_calls = []
        self.post_payloads = []

    def get(self, url, params, timeout):
        self.get_calls.append((url, dict(params), timeout))
        if params.get("part") == "id,snippet" and params.get("mine") == "true":
            return FakeResponse(self.channel_payload)
        return FakeResponse(self.video_payloads.pop(0) if self.video_payloads else {"items": []})

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return FakeResponse(self.post_payloads.pop(0) if self.post_payloads else {})


class MemoryKeyring:
    __module__ = "tests.test_youtube"

    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, value):
        self.values[(service, username)] = value

    def delete_password(self, service, username):
        self.values.pop((service, username), None)


def manifest_with_videos(count=3, thread_number="900000201"):
    manifest = make_manifest(thread_number=thread_number)
    manifest["youtube"] = [
        {
            "video_id": f"{index:011d}",
            "original_url": f"https://youtu.be/{index:011d}",
            "canonical_url": f"https://www.youtube.com/watch?v={index:011d}",
            "post_number": str(index),
        }
        for index in range(count)
    ]
    from desuarchive_playlists.manifest import fingerprint_manifest

    manifest["fingerprint"] = fingerprint_manifest(manifest)
    return manifest


class YouTubeReadTests(unittest.TestCase):
    def test_allowlisted_client_uses_exact_read_requests_and_no_playlist_method(self):
        session = FakeSession({"items": [{"id": "UC-one", "snippet": {"title": "One"}}]})
        client = AuthorizedYouTubeClient(session, base_url="http://127.0.0.1:8765/youtube/v3", revoke_url="http://127.0.0.1:8765/revoke")
        candidates = client.list_channels()
        self.assertEqual(candidates[0].channel_id, "UC-one")
        client.list_videos(["abcdefghijk"])
        self.assertEqual(session.get_calls[0][1], {"part": "id,snippet", "mine": "true"})
        self.assertEqual(session.get_calls[1][1], {"part": "id,status", "id": "abcdefghijk"})
        client.revoke("refresh-secret")
        self.assertEqual(session.post_calls[0][0], "http://127.0.0.1:8765/revoke")
        self.assertEqual(session.post_calls[0][1]["data"], {"token": "refresh-secret"})
        self.assertNotIn("refresh-secret", session.post_calls[0][0])
        with self.assertRaises(YouTubeAllowlistError):
            client.list_videos([str(index) for index in range(MAX_VIDEO_IDS_PER_REQUEST + 1)])

    def test_write_profile_uses_exact_private_playlist_requests_and_read_profile_rejects_them(self):
        session = FakeSession()
        session.post_payloads = [{"id": "PL-one"}, {"id": "PI-one"}]
        client = AuthorizedYouTubeClient(
            session,
            base_url="http://127.0.0.1:8765/youtube/v3",
            revoke_url="http://127.0.0.1:8765/revoke",
            profile="write",
        )
        self.assertEqual(client.create_playlist("/bleep/ 0919261945", "marker", privacy_status="private"), {"id": "PL-one"})
        self.assertEqual(client.insert_playlist_item("PL-one", "abcdefghijk"), {"id": "PI-one"})
        self.assertEqual(session.post_calls[0][1]["params"], {"part": "snippet,status"})
        self.assertEqual(
            session.post_calls[0][1]["json"],
            {
                "snippet": {"title": "/bleep/ 0919261945", "description": "marker"},
                "status": {"privacyStatus": "private"},
            },
        )
        self.assertEqual(session.post_calls[1][1]["params"], {"part": "snippet"})
        self.assertEqual(
            session.post_calls[1][1]["json"],
            {
                "snippet": {
                    "playlistId": "PL-one",
                    "resourceId": {"kind": "youtube#video", "videoId": "abcdefghijk"},
                }
            },
        )
        read_client = AuthorizedYouTubeClient(
            FakeSession(),
            base_url="http://127.0.0.1:8765/youtube/v3",
            revoke_url="http://127.0.0.1:8765/revoke",
        )
        with self.assertRaises(YouTubeAllowlistError):
            read_client.create_playlist("title", "description")

    def test_write_profile_can_run_allowlisted_channel_and_video_reads(self):
        session = FakeSession(
            {"items": [{"id": "UC-write", "snippet": {"title": "Writer"}}]},
            [{"items": [{"id": "abcdefghijk", "status": {"privacyStatus": "public", "uploadStatus": "processed"}}]}],
        )
        client = AuthorizedYouTubeClient(
            session,
            base_url="http://127.0.0.1:8765/youtube/v3",
            revoke_url="http://127.0.0.1:8765/revoke",
            profile="write",
        )
        self.assertEqual(client.list_channels()[0].channel_id, "UC-write")
        self.assertEqual(client.list_videos(["abcdefghijk"])["items"][0]["id"], "abcdefghijk")
        self.assertEqual(len(session.get_calls), 2)

    def test_playlist_reads_return_one_sanitized_page_and_next_token(self):
        session = FakeSession(
            video_payloads=[
                {
                    "items": [
                        {
                            "id": "PL-one",
                            "snippet": {"title": "Title", "description": "marker", "unexpected": "drop"},
                            "status": {"privacyStatus": "private"},
                        },
                        {"id": "PL-other", "snippet": {"description": "else"}, "status": {}},
                    ],
                    "nextPageToken": "page-2",
                },
                {
                    "items": [
                        {
                            "id": "PI-one",
                            "snippet": {
                                "resourceId": {"videoId": "abcdefghijk"},
                                "position": 0,
                                "title": "drop",
                            },
                        }
                    ]
                },
            ]
        )
        client = AuthorizedYouTubeClient(
            session,
            base_url="http://127.0.0.1:8765/youtube/v3",
            revoke_url="http://127.0.0.1:8765/revoke",
            profile="write",
        )
        playlists = client.list_playlists(marker="marker")
        self.assertEqual(playlists.items, ({"id": "PL-one", "title": "Title", "description": "marker", "privacy_status": "private"},))
        self.assertEqual(playlists.next_page_token, "page-2")
        items = client.list_playlist_items("PL-one", page_token="page-2")
        self.assertEqual(items.items, ({"id": "PI-one", "video_id": "abcdefghijk", "position": 0},))
        self.assertIsNone(items.next_page_token)
        self.assertNotIn("pageToken", session.get_calls[0][1])
        self.assertEqual(session.get_calls[1][1]["pageToken"], "page-2")

    def test_validation_maps_by_id_batches_fifty_and_is_conservative(self):
        ids = [f"{index:011d}" for index in range(51)]
        first = {"items": [{"id": ids[1], "status": {"privacyStatus": "public", "uploadStatus": "processed"}}, {"id": ids[0], "status": {"privacyStatus": "private", "uploadStatus": "processed"}}]}
        second = {"items": [{"id": ids[50], "status": {"privacyStatus": "public", "uploadStatus": "deleted"}}]}
        session = FakeSession(video_payloads=[first, second])
        client = AuthorizedYouTubeClient(session, base_url="http://127.0.0.1:8765/youtube/v3", revoke_url="http://127.0.0.1:8765/revoke")
        outcomes = []
        for start in (0, 50):
            batch = ids[start : start + 50]
            outcomes.extend(validate_video_response(batch, client.list_videos(batch)))
        self.assertEqual(len(session.get_calls), 2)
        self.assertEqual(outcomes[0].reason, "private")
        self.assertEqual(outcomes[1].outcome, "accepted")
        self.assertEqual(outcomes[2].reason, "unavailable")
        self.assertEqual(outcomes[-1].reason, "unusable_upload_status")

    def test_service_journals_reads_and_channel_review_approval_is_separate(self):
        manifest = manifest_with_videos(2)
        session = FakeSession(
            {"items": [{"id": "UC-one", "snippet": {"title": "One"}}, {"id": "UC-two", "snippet": {"title": "Two"}}]},
            [{"items": [{"id": "00000000000", "status": {"privacyStatus": "public", "uploadStatus": "processed"}}]}],
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            with ManifestStore(path) as store:
                store.accept_manifest(manifest)
                canonical_before = store.get_canonical_json(manifest["fingerprint"])
                service = YouTubeReadService(
                    store,
                    AuthorizedYouTubeClient(session, base_url="http://127.0.0.1:8765/youtube/v3", revoke_url="http://127.0.0.1:8765/revoke"),
                )
                service.discover_channels()
                service.select_channel("UC-one", "UC-one")
                service.validate_manifest(manifest["fingerprint"])
                review = service.build_review(manifest["fingerprint"])
                self.assertEqual(review["approval_scope"], APPROVAL_SCOPE_CHANNEL_BOUND)
                self.assertFalse(review["write_eligible"])
                self.assertEqual(channel_review_fingerprint(review), review["fingerprint"])
                self.assertEqual([row["operation"] for row in store.list_youtube_api_journal()], ["channels.list", "videos.list"])
                approved = service.approve(manifest["fingerprint"], review["fingerprint"])
                self.assertEqual(approved.state, "approved")
                self.assertFalse(store.get_approval(manifest["fingerprint"]).reviewed)
                self.assertEqual(store.get_canonical_json(manifest["fingerprint"]), canonical_before)
                service.select_channel("UC-two", "UC-two")
                changed = service.build_review(manifest["fingerprint"])
                self.assertNotEqual(changed["fingerprint"], review["fingerprint"])
                self.assertEqual(store.get_channel_approval(manifest["fingerprint"]).state, "unapproved")

    def test_thirty_day_refresh_or_delete_tracking_never_deletes_manifest(self):
        manifest = manifest_with_videos(1, thread_number="900000203")
        with tempfile.TemporaryDirectory() as directory:
            with ManifestStore(Path(directory) / "state.sqlite3") as store:
                store.accept_manifest(manifest)
                store.track_youtube_data("video_validation", manifest_fingerprint=manifest["fingerprint"], refreshed_at="2026-01-01T00:00:00Z")
                self.assertEqual(len(store.due_youtube_data(as_of="2026-01-30T23:59:59Z")), 0)
                self.assertEqual(len(store.due_youtube_data(as_of="2026-01-31T00:00:00Z")), 1)
                self.assertEqual(store.delete_expired_youtube_data(as_of="2026-01-31T00:00:00Z"), 1)
                self.assertEqual(store.get_manifest(manifest["fingerprint"]), manifest)
                self.assertIsNotNone(store.list_youtube_data_retention()[0]["deleted_at"])

    def test_read_journal_rejects_sensitive_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            with ManifestStore(Path(directory) / "state.sqlite3") as store:
                with self.assertRaises(StorageError):
                    store.record_youtube_api_read("channels.list", 1, detail={"refresh_token": "secret"})

    def test_channel_review_is_pure_and_network_is_not_used(self):
        manifest = manifest_with_videos(1, thread_number="900000202")
        channel = ChannelCandidate("UC-one", "One")
        review = build_channel_review(manifest, channel, [VideoValidation("00000000000", "accepted", "usable", "public", "processed")])
        with patch("socket.socket", side_effect=AssertionError("review must not open a socket")):
            again = build_channel_review(json.loads(json.dumps(manifest)), channel, review["youtube"][0]["validation"] and [review["youtube"][0]["validation"]])
        self.assertEqual(again["fingerprint"], review["fingerprint"])

    def test_channel_read_quota_is_separate_from_the_established_write_estimate(self):
        from desuarchive_playlists.youtube import calculate_channel_read_quota

        self.assertEqual(calculate_channel_read_quota(169), 5)
        manifest = manifest_with_videos(2, thread_number="900000204")
        channel = ChannelCandidate("UC-one", "One")
        validations = [
            VideoValidation(item["video_id"], "accepted", "usable", "public", "processed")
            for item in manifest["youtube"]
        ]
        review = build_channel_review(manifest, channel, validations)
        self.assertEqual(review["quota"]["estimated_units"], 150)
        self.assertEqual(review["read_quota"]["estimated_units"], 2)


class OAuthTests(unittest.TestCase):
    def test_active_profile_binds_keyring_grant_to_local_metadata_and_fails_closed(self):
        backend = MemoryKeyring()
        token_store = TokenStore(backend=backend)
        oauth = DesktopOAuth(token_store)
        with tempfile.TemporaryDirectory() as directory:
            with ManifestStore(Path(directory) / "state.sqlite3") as store:
                store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE])
                token_store.put({"token": "access", "refresh_token": "refresh", "scopes": [YOUTUBE_WRITE_SCOPE]})
                self.assertEqual(oauth.authorized_profile(store=store), "write")

                token_store.put({"token": "access", "refresh_token": "refresh", "scopes": [YOUTUBE_READONLY_SCOPE]})
                with self.assertRaises(OAuthConfigurationError):
                    oauth.authorized_profile(store=store)

                token_store.put({"token": "access", "refresh_token": "refresh", "scopes": [YOUTUBE_WRITE_SCOPE]})
                store.store_oauth_metadata([YOUTUBE_READONLY_SCOPE])
                with self.assertRaises(OAuthConfigurationError):
                    oauth.authorized_profile(store=store)

                store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE], reauthorization_required=True)
                with self.assertRaises(ReauthorizationRequired):
                    oauth.authorized_profile(store=store)

    def test_token_store_fails_closed_without_a_recognized_os_backend(self):
        with patch.dict("sys.modules", {"keyring": None}):
            with self.assertRaises(KeyringUnavailableError):
                TokenStore().get()

    def test_explicit_keyring_never_writes_a_plaintext_file_and_round_trips(self):
        backend = MemoryKeyring()
        store = TokenStore(backend=backend)
        value = {"token": "access-secret", "refresh_token": "refresh-secret", "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]}
        store.put(value)
        self.assertEqual(store.get(), value)
        store.delete()
        self.assertIsNone(store.get())
        write_value = {"token": "access", "refresh_token": "refresh", "scopes": [YOUTUBE_WRITE_SCOPE]}
        store.put(write_value)
        self.assertEqual(store.get(), write_value)
        with self.assertRaises(OAuthConfigurationError):
            store.put({"token": "access", "refresh_token": "refresh", "scopes": ["https://www.googleapis.com/auth/youtube.upload"]})
        with self.assertRaises(OAuthConfigurationError):
            store.put({"token": "access", "refresh_token": "refresh"})

    def test_revoke_posts_refresh_token_then_clears_local_state_but_delete_local_does_not_network(self):
        backend = MemoryKeyring()
        token_store = TokenStore(backend=backend)
        token_store.put({"token": "access-secret", "refresh_token": "refresh-secret", "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]})
        calls = []

        class RevokeClient:
            def revoke(self, token):
                calls.append(token)

        oauth = DesktopOAuth(token_store)
        oauth.revoke(RevokeClient())
        self.assertEqual(calls, ["refresh-secret"])
        self.assertIsNone(token_store.get())

        token_store.put({"token": "access-secret", "refresh_token": "refresh-secret", "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]})
        with patch.object(RevokeClient, "revoke", side_effect=AssertionError("delete-local must not revoke")):
            oauth.delete_local()
        self.assertIsNone(token_store.get())

    def test_tokens_never_enter_sqlite_or_wrapped_error_text(self):
        token = "refresh-secret-sentinel"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            with ManifestStore(path) as store:
                store.record_youtube_api_read("channels.list", 1)
                self.assertNotIn(token.encode(), path.read_bytes())

        class FailingClient:
            def revoke(self, _token):
                raise RuntimeError(f"server echoed {token}")

        token_store = TokenStore(backend=MemoryKeyring())
        token_store.put({"token": "access", "refresh_token": token, "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]})
        with self.assertRaises(Exception) as caught:
            DesktopOAuth(token_store).revoke(FailingClient())
        self.assertNotIn(token, str(caught.exception))

    def test_client_config_rejects_web_and_authorization_requests_fresh_pkce_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "client.json"
            config.write_text(json.dumps({"installed": {"client_id": "id", "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token"}}), encoding="utf-8")
            web = Path(directory) / "web.json"
            web.write_text(json.dumps({"web": {"client_id": "id", "auth_uri": "x", "token_uri": "y"}}), encoding="utf-8")
            with self.assertRaises(OAuthConfigurationError):
                from desuarchive_playlists.oauth import load_desktop_client_config
                load_desktop_client_config(web)
            calls = {}

            class Flow:
                def run_local_server(self, **kwargs):
                    calls.update(kwargs)
                    return {"token": "access-secret", "refresh_token": "refresh-secret", "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]}

            def factory(path, **kwargs):
                calls["factory"] = kwargs
                return Flow()

            result = DesktopOAuth(
                TokenStore(backend=MemoryKeyring()),
                flow_factory=factory,
                state_factory=lambda: "state-value-123456",
                verifier_factory=lambda: "v" * 64,
            ).authorize(config)
            self.assertEqual(result.scopes, ("https://www.googleapis.com/auth/youtube.readonly",))
            self.assertEqual(calls["factory"]["autogenerate_code_verifier"], False)
            self.assertEqual(calls["state"], "state-value-123456")
            self.assertEqual(calls["code_challenge_method"], "S256")
            self.assertEqual(calls["host"], "127.0.0.1")
            self.assertFalse(calls["redirect_uri_trailing_slash"])
            self.assertEqual(calls["port"], 0)

    def test_reauthorize_requests_consent_and_offline_for_exact_profile_with_pkce(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "client.json"
            config.write_text(json.dumps({"installed": {"client_id": "id", "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token"}}), encoding="utf-8")
            calls = {}

            class Flow:
                def run_local_server(self, **kwargs):
                    calls.update(kwargs)
                    return {
                        "token": "write-access",
                        "refresh_token": "fresh-write-refresh",
                        "scopes": [YOUTUBE_WRITE_SCOPE],
                    }

            def factory(path, **kwargs):
                calls["factory"] = kwargs
                return Flow()

            class LocalState:
                def __init__(self):
                    self.deleted_with_preserved_backlog = None

                def delete_youtube_data(self, *, preserve_backlog):
                    self.deleted_with_preserved_backlog = preserve_backlog

            keyring = MemoryKeyring()
            token_store = TokenStore(backend=keyring)
            token_store.put({
                "token": "old-access",
                "refresh_token": "old-refresh",
                "scopes": [YOUTUBE_READONLY_SCOPE],
            })
            local_state = LocalState()
            result = DesktopOAuth(
                token_store,
                flow_factory=factory,
                state_factory=lambda: "fresh-state-value-123456",
                verifier_factory=lambda: "p" * 64,
            ).reauthorize(config, store=local_state, profile="write")

            self.assertEqual(result.scopes, (YOUTUBE_WRITE_SCOPE,))
            self.assertEqual(local_state.deleted_with_preserved_backlog, True)
            self.assertEqual(calls["factory"]["scopes"], [YOUTUBE_WRITE_SCOPE])
            self.assertFalse(calls["factory"]["autogenerate_code_verifier"])
            self.assertEqual(calls["state"], "fresh-state-value-123456")
            self.assertEqual(calls["code_challenge_method"], "S256")
            self.assertEqual(calls["prompt"], "consent")
            self.assertEqual(calls["access_type"], "offline")
            stored = token_store.get()
            self.assertEqual(stored["refresh_token"], "fresh-write-refresh")
            self.assertEqual(stored["scopes"], [YOUTUBE_WRITE_SCOPE])


if __name__ == "__main__":
    unittest.main()
