"""Local-only status dashboard; its callbacks must not expose secrets."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import binascii
import hmac
import json
from typing import Any, Callable


_PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Playlist companion</title><style>
:root{color-scheme:light;--ink:#172b2b;--muted:#697b76;--line:#dce7df;--green:#285b48;--pale:#eaf2eb;--paper:#f6f8f3}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 system-ui,-apple-system,sans-serif}button{font:inherit}
.shell{max-width:1180px;margin:auto;padding:36px 36px 55px}.top{display:flex;align-items:center;justify-content:space-between;gap:20px}.brand{display:flex;align-items:center;gap:12px;font-weight:750;letter-spacing:-.03em}.mark{display:grid;place-items:center;width:37px;height:37px;border-radius:12px;background:var(--green);color:white;font-size:19px}.local{font-size:12px;color:var(--muted);font-weight:600;letter-spacing:.04em}.local:before,.dot:before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:#71a97f;margin-right:8px;vertical-align:middle}
.hero{display:flex;justify-content:space-between;align-items:end;gap:20px;margin:58px 0 27px}.eyebrow{text-transform:uppercase;letter-spacing:.15em;font-weight:750;color:#6b8576;font-size:11px}h1{font-size:38px;line-height:1.12;letter-spacing:-.05em;margin:8px 0 9px}p{margin:0;color:var(--muted)}.button{border:0;border-radius:10px;padding:12px 19px;background:var(--green);color:white;font-weight:650;cursor:pointer;white-space:nowrap}.button:hover{background:#1b4938}.button:disabled{opacity:.55;cursor:wait}.error{color:#a03939;min-height:22px;font-size:13px;margin:0 0 8px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}.card{background:white;border:1px solid var(--line);border-radius:16px;padding:23px;box-shadow:0 3px 14px #24452b06}.wide{grid-column:span 2}.label{color:var(--muted);font-size:12px;font-weight:700;letter-spacing:.035em}.value{font-size:29px;font-weight:700;letter-spacing:-.045em;margin:10px 0 2px;overflow-wrap:anywhere}.sub{color:var(--muted);font-size:13px}.status{display:inline-flex;align-items:center;border-radius:20px;background:var(--pale);color:var(--green);font-size:12px;font-weight:700;padding:5px 10px}.section-title{font-size:17px;font-weight:700;letter-spacing:-.025em;margin:0}.section-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:19px}.table-head,.row{display:grid;grid-template-columns:2fr 1fr 1fr;gap:12px;align-items:center}.table-head{font-size:12px;color:#536b60;font-weight:700;text-transform:uppercase;letter-spacing:.06em;padding-bottom:10px}.row{padding:14px 0;border-top:1px solid #edf2ed;font-size:13px}.row span{overflow-wrap:anywhere}.row span:first-child{font-weight:650}.empty{padding:18px 0;color:var(--muted);font-size:13px}.detail{display:flex;justify-content:space-between;gap:10px;padding:13px 0;border-top:1px solid #edf2ed;font-size:13px}.detail span:last-child{text-align:right;font-weight:650;overflow-wrap:anywhere}.foot{margin-top:22px;color:#8a9991;font-size:12px}.foot span{float:right}
.mobile-overview{display:none}
@media(max-width:700px){.mobile-overview{display:block;padding:10px 16px}.mobile-overview .detail{padding:5px 0}.mobile-overview .detail:first-child{border-top:0}.shell{padding:20px 18px 36px}.hero{margin:28px 0 16px;align-items:start;flex-direction:column;gap:14px}h1{font-size:30px}.grid{grid-template-columns:1fr;gap:10px}.summary{padding:12px 16px;display:grid;grid-template-columns:1fr auto;gap:2px 12px;align-items:baseline}.summary .value{font-size:21px;margin:0;text-align:right}.summary .sub{grid-column:1 / -1}.wide{grid-column:auto}.table-head,.row{grid-template-columns:1.6fr 1fr 1fr;gap:8px}.detail{padding:10px 0}}
</style></head><body><main class="shell"><header class="top"><div class="brand"><div class="mark">♫</div><span>playlist companion</span></div><div class="local">LOCAL DASHBOARD</div></header>
<section class="hero"><div><h1>Playlist queue</h1><p>Local automation status and upcoming work.</p></div><button id="toggle" class="button" disabled>Loading…</button></section><div id="error" class="error" role="status" aria-live="polite"></div>
<div class="grid"><section class="card summary"><div class="label">AUTOMATION</div><div class="value" id="state">Loading…</div><div class="sub" id="message">Checking local status</div></section><section class="card summary"><div class="label">EXPECTED DISTINCT VIDEOS</div><div class="value" id="waiting">—</div><div class="sub">Local estimate for a new playlist</div><div class="sub" id="queue-breakdown">—</div><div class="sub" id="queue-pending"></div><div class="sub" id="queue-manifests"></div><div class="sub" id="queue-status">—</div></section><section class="card summary"><div class="label">NEXT ELIGIBLE RUN</div><div class="value" id="next">—</div><div class="sub" id="next-detail">When the worker is eligible</div></section>
<section class="card mobile-overview"><div class="detail"><span>Active playlist</span><span id="active-playlist">—</span></div><div class="detail"><span>Quota available</span><span id="mobile-available">—</span></div><div class="detail"><span>Confirmed channel</span><span id="mobile-channel">—</span></div><div class="detail"><span>Playlist visibility</span><span id="mobile-visibility">—</span></div></section><section class="card wide"><div class="section-head"><h2 class="section-title">Recent playlists</h2></div><div class="table-head"><span>Playlist</span><span>Status</span><span>Next run</span></div><div id="playlists"><div class="empty">Loading playlists…</div></div></section><section class="card"><div class="section-head"><h2 class="section-title">At a glance</h2></div><div class="detail"><span>Confirmed channel</span><span id="channel">—</span></div><div class="detail"><span>Playlist visibility</span><span id="visibility">—</span></div><div class="detail"><span>Inbox</span><span id="inbox">—</span></div><div class="detail"><span>Quota used</span><span id="used">—</span></div><div class="detail"><span>Quota available</span><span id="available">—</span></div></section></div></main>
<script>
'use strict';
const el = id => document.getElementById(id);
const show = value => value === undefined || value === null || value === '' ? '—' : String(value);
const count = value => Number.isSafeInteger(value) ? value.toLocaleString() : show(value);
const date = value => { if (!value) return '—'; const parsed = new Date(value); return isNaN(parsed) ? String(value) : parsed.toLocaleString(undefined,{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}); };
let paused = false;
function render(s) {
  const queue = s.queue && typeof s.queue === 'object' ? s.queue : {};
  const quota = s.quota && typeof s.quota === 'object' ? s.quota : {};
  paused = s.paused === true;
  const policy = s.policy && typeof s.policy === 'object' ? s.policy : {};
  let channel = s.confirmed_channel ?? s.target_channel ?? s.channel ?? s.channel_id ?? policy.channel_id;
  if (channel && typeof channel === 'object') channel = channel.title || channel.name || channel.channel_id || channel.id;
  const visibility = s.visibility ?? s.playlist_visibility ?? s.privacy_status ?? policy.privacy_status;
  el('channel').textContent = show(channel);
  el('visibility').textContent = show(visibility);
  el('mobile-channel').textContent = show(channel);
  el('mobile-visibility').textContent = show(visibility);
  el('state').textContent = s.writes_enabled === false ? 'Intake only' : paused ? 'Paused' : show(s.state || (s.enabled === false ? 'Disabled' : s.enabled === true ? 'Active' : 'Unknown'));
  el('message').textContent = paused ? 'Paused until resumed' : show(s.message || (s.writes_enabled === false ? 'Unattended writes are disabled' : 'Monitoring local activity'));
  const expected = queue.expected_distinct_videos ?? s.expected_distinct_videos;
  const waiting = queue.validated_waiting_distinct_videos ?? s.validated_waiting_distinct_videos ?? queue.waiting_distinct_videos ?? queue.waiting ?? s.waiting_distinct_videos;
  const pending = queue.pending_validation_distinct_videos ?? s.pending_validation_distinct_videos;
  const manifests = queue.pending_manifest_count ?? s.pending_manifest_count;
  const capacity = queue.window_capacity ?? s.window_capacity;
  el('waiting').textContent = count(expected);
  const hasThreshold = Number.isSafeInteger(capacity) && capacity > 0;
  el('queue-breakdown').textContent = waiting != null ? (hasThreshold ? `${count(waiting)} of ${count(capacity)} validated videos needed for a new batch` : `${count(waiting)} validated waiting`) : (hasThreshold ? `${count(capacity)} validated videos needed for a new batch` : '');
  el('queue-pending').textContent = pending != null ? `${count(pending)} additional videos awaiting YouTube validation` : '';
  el('queue-manifests').textContent = manifests != null ? `${count(manifests)} pending ${manifests === 1 ? 'thread' : 'threads'}` : '';
  el('next').textContent = paused ? '—' : date(s.next_run_at ?? queue.next_run_at);
  el('next-detail').textContent = paused ? 'Paused until resumed' : s.writes_enabled === false ? 'Unattended writes are disabled' : 'When the worker is eligible';
  let inbox = s.inbox_count ?? s.inbox;
  if (inbox && typeof inbox === 'object') inbox = inbox.pending ?? inbox.count ?? inbox.unapproved;
  el('inbox').textContent = show(inbox);
  el('used').textContent = show(quota.used_units ?? quota.quota_used_units ?? s.quota_used_units ?? queue.quota_used_units);
  el('available').textContent = show(quota.available_units ?? quota.quota_available_units ?? s.quota_available_units ?? queue.quota_available_units);
  el('mobile-available').textContent = el('available').textContent;
  const reason = queue.ready_reason ?? s.ready_reason;
  const thresholdReasons = ['not enough distinct videos for a full quota window', 'not enough distinct usable waiting videos for one clean quota window'];
  el('queue-status').textContent = hasThreshold && typeof reason === 'string' && thresholdReasons.includes(reason.trim().toLowerCase()) ? '' : (reason == null ? '' : show(reason));
  const rows = el('playlists'); rows.replaceChildren();
  const batches = Array.isArray(s.batches) ? s.batches : Array.isArray(queue.batches) ? queue.batches : [];
  const active = batches.find(batch => batch.state === 'running' || batch.state === 'allocated');
  el('active-playlist').textContent = show(active && (active.playlist_title || active.title));
  if (!batches.length) { const empty = document.createElement('div'); empty.className = 'empty'; empty.textContent = 'No playlists yet. Your batches will appear here.'; rows.append(empty); }
  for (const batch of batches.slice().reverse().slice(0, 8)) { const row = document.createElement('div'); row.className = 'row'; for (const value of [batch.playlist_title || batch.title || 'Untitled playlist', batch.state || '—', date(batch.next_run_at)]) { const cell = document.createElement('span'); cell.textContent = show(value); row.append(cell); } rows.append(row); }
  const button = el('toggle');
  button.textContent = s.writes_enabled === false ? 'Intake only' : paused ? 'Resume automation' : 'Pause automation';
  button.disabled = s.writes_enabled === false || (paused && (s.writes_enabled !== true || !channel || visibility !== 'private'));
  button.title = button.disabled && s.writes_enabled !== false ? 'Target channel and private visibility are required to resume' : '';
}
async function refresh() { try { const response = await fetch('/api/status', {cache:'no-store'}); if (!response.ok) throw new Error(); render(await response.json()); el('error').textContent = ''; } catch (_) { el('error').textContent = 'Could not load local status. Retrying…'; el('toggle').disabled = true; } }
el('toggle').addEventListener('click', async () => { const button = el('toggle'); button.disabled = true; try { const response = await fetch(paused ? '/api/resume' : '/api/pause', {method:'POST', headers:{'X-Dashboard-Request':'1'}}); if (!response.ok) throw new Error(); await refresh(); } catch (_) { el('error').textContent = 'Could not update automation. Please try again.'; button.disabled = false; } });
refresh(); setInterval(refresh, 10000);
</script></body></html>'''


class DashboardServer(ThreadingHTTPServer):
    """Serve a sanitized snapshot and local pause control on IPv4 loopback."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], snapshot: Callable[[], dict[str, Any]], set_paused: Callable[[bool], Any], *, access_token: str | None = None):
        if access_token is not None and (not isinstance(access_token, str) or not access_token):
            raise ValueError("access token must be a non-empty string")
        if server_address[0] != "127.0.0.1":
            raise ValueError("dashboard must bind to 127.0.0.1")
        self.snapshot = snapshot
        self.set_paused = set_paused
        self._basic_credentials = None if access_token is None else ("local:" + access_token).encode("utf-8")
        super().__init__(server_address, _Handler)
        port = self.server_address[1]
        self.authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
        self.origin = f"http://{self.authority}"


class _Handler(BaseHTTPRequestHandler):
    server: DashboardServer

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        expected = self.server._basic_credentials
        if expected is None:
            return True
        headers = self.headers.get_all("Authorization", [])
        candidate = b""
        if len(headers) == 1:
            scheme, separator, encoded = headers[0].partition(" ")
            if separator and scheme.lower() == "basic":
                try:
                    candidate = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error):
                    pass
        if not hmac.compare_digest(candidate, expected):
            self._send(401, b"Authentication required", challenge=True)
            return False
        return True

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes = b"", content_type: str = "text/plain; charset=utf-8", *, challenge: bool = False) -> None:
        self.send_response(status)
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="Playlist companion", charset="UTF-8"')
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _valid_request(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        return (hosts == [self.server.authority] and len(origins) <= 1
                and (not origins or origins == [self.server.origin])
                and self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none"))

    def do_GET(self) -> None:
        if not self._valid_request():
            self._send(403)
            return
        if self.path == "/":
            self._send(200, _PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/status":
            try:
                body = json.dumps(self.server.snapshot(), allow_nan=False).encode()
            except Exception:
                self._send(500, b"Status unavailable")
                return
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404)

    def do_POST(self) -> None:
        if (not self._valid_request() or self.headers.get_all("Origin", []) != [self.server.origin]
                or self.headers.get_all("X-Dashboard-Request", []) != ["1"]
                or self.headers.get("Content-Length", "0") != "0"
                or self.headers.get("Transfer-Encoding") is not None):
            self._send(403)
            return
        if self.path not in ("/api/pause", "/api/resume"):
            self._send(404)
            return
        try:
            self.server.set_paused(self.path == "/api/pause")
        except Exception:
            self._send(500, b"Could not update automation")
            return
        self._send(204)
