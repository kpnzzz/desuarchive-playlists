"""Headless Firefox checks for the local extension and loaded-DOM seam.

The tests never open a Desuarchive URL.  The sanitized fixture is loaded from
``file://`` or loopback and the extension sources are evaluated against that
already loaded DOM, so a successful run cannot require archive or archive-
asset I/O.
"""

from __future__ import annotations

import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from desuarchive_playlists.http import CompanionHTTPServer
from desuarchive_playlists.pairing import Pairing
from desuarchive_playlists.storage import ManifestStore
from tests.test_storage import make_manifest


try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.firefox.options import Options
    from selenium.webdriver.firefox.service import Service
except ImportError:  # The default Python test environment need not include Selenium.
    webdriver = None


ROOT = Path(__file__).parents[1]
HTML_FIXTURE = ROOT / "fixtures" / "sanitized" / "foolfuuka_typical_thread.html"
EXPECTED_FIXTURE = ROOT / "fixtures" / "sanitized" / "foolfuuka_typical_thread.expected.json"
EXTENSION_DIR = ROOT / "extension"
XPI_CANDIDATES = tuple((ROOT / ".artifacts" / "web-ext").glob("*.zip"))


class QuietFixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass


@unittest.skipUnless(webdriver is not None, "Selenium is available only in the project test venv")
@unittest.skipUnless(HTML_FIXTURE.exists(), "sanitized browser fixture is absent")
@unittest.skipUnless(EXTENSION_DIR.exists(), "extension is absent")
class FirefoxExtensionTests(unittest.TestCase):
    def test_loaded_dom_message_round_trip_uses_firefox_listener_response(self):
        """The production content listener must return a response to Firefox."""
        if not XPI_CANDIDATES:
            self.skipTest("run the local web-ext build before the browser test")

        # Serve only the checked-in sanitized fixture from loopback.  This
        # keeps the messaging seam real while making the browser input fully
        # offline and deterministic.
        handler = partial(
            QuietFixtureHandler,
            directory=str(HTML_FIXTURE.parent),
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        fixture_url = f"http://127.0.0.1:{server.server_port}/{HTML_FIXTURE.name}"

        os.environ.setdefault("SE_CACHE_PATH", str(ROOT / ".tools" / "selenium-cache"))
        options = Options()
        options.add_argument("-headless")
        options.set_preference("toolkit.telemetry.enabled", False)
        options.set_preference("datareporting.policy.dataSubmissionEnabled", False)
        options.set_preference("app.update.enabled", False)
        options.set_preference("network.trr.mode", 5)
        local_drivers = sorted((ROOT / ".tools" / "selenium-cache" / "geckodriver").glob("**/geckodriver"))
        service = Service(
            executable_path=str(local_drivers[-1]) if local_drivers else None,
            service_args=["--allow-system-access"],
        )
        driver = webdriver.Firefox(options=options, service=service)
        try:
            addon_id = driver.install_addon(str(XPI_CANDIDATES[0].resolve()), temporary=True)
            driver.get(fixture_url)
            self.assertEqual(driver.title, "/mu/ - Music » Thread #900000001")

            # Open the extension page in a second tab, as a popup invocation
            # would, while retaining the loaded fixture tab as the target.
            driver.set_context("chrome")
            popup_url = driver.execute_script(
                "return WebExtensionPolicy.getByID(arguments[0]).getURL('popup.html');",
                addon_id,
            )
            driver.set_context("content")
            driver.switch_to.new_window("tab")
            driver.get(popup_url)

            # This is the production injection/message sequence from popup.js
            # executed by Firefox itself.  A synchronous listener return is
            # silently discarded by Firefox, so the assertion below is red
            # until content.js returns a supported async response.
            response = driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                const fixtureUrl = arguments[0];
                (async () => {
                  const allTabs = await browser.tabs.query({});
                  const matches = allTabs.filter((candidate) => candidate.url === fixtureUrl);
                  if (matches.length !== 1) {
                    throw new Error(`expected one fixture tab, got ${matches.length}: ${JSON.stringify(allTabs.map((candidate) => candidate.url))}`);
                  }
                  const tab = matches[0];
                  await browser.scripting.executeScript({
                    target: {tabId: tab.id, frameIds: [0]},
                    files: ["src/media.js", "src/parser.js", "src/content.js"],
                  });
                  const value = await browser.tabs.sendMessage(tab.id, {
                    type: "extract-loaded-document",
                    options: {
                      sourceUrl: "https://desuarchive.org/mu/thread/900000001/",
                      extractedAt: "2026-01-01T00:00:00Z",
                    },
                  }, {frameId: 0});
                  const unrelated = await browser.tabs.sendMessage(tab.id, {
                    type: "unrelated-test-message",
                  }, {frameId: 0});
                  return {hasValue: value !== undefined, value, unrelatedUndefined: unrelated === undefined};
                })().then((value) => done({ok: true, ...value}))
                  .catch((error) => done({ok: false, error: String(error)}));
                """,
                fixture_url,
            )
            self.assertTrue(response["ok"], response)
            self.assertTrue(response["hasValue"], response)
            self.assertTrue(response["unrelatedUndefined"], response)
            self.assertTrue(response["value"]["complete"], response)
            self.assertEqual(response["value"]["post_order"], [
                "900000001",
                "900000002",
                "900000003",
                "900000004",
                "900000005",
            ])
        finally:
            driver.quit()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)

    def test_loaded_dom_extraction_and_explicit_popup_gate(self):
        if not XPI_CANDIDATES:
            self.skipTest("run the local web-ext build before the browser test")

        # Keep Selenium Manager's geckodriver cache inside the ignored project
        # tool cache.  No system package or global browser profile is changed.
        os.environ.setdefault("SE_CACHE_PATH", str(ROOT / ".tools" / "selenium-cache"))
        options = Options()
        options.add_argument("-headless")
        options.set_preference("toolkit.telemetry.enabled", False)
        options.set_preference("datareporting.policy.dataSubmissionEnabled", False)
        options.set_preference("app.update.enabled", False)
        options.set_preference("network.trr.mode", 5)
        local_drivers = sorted((ROOT / ".tools" / "selenium-cache" / "geckodriver").glob("**/geckodriver"))
        service = Service(
            executable_path=str(local_drivers[-1]) if local_drivers else None,
            service_args=["--allow-system-access"],
        )
        driver = webdriver.Firefox(options=options, service=service)
        try:
            addon_id = driver.install_addon(str(XPI_CANDIDATES[0].resolve()), temporary=True)
            driver.get(HTML_FIXTURE.resolve().as_uri())
            self.assertEqual(driver.title, "/mu/ - Music » Thread #900000001")

            # No persistent content script is declared; before any explicit
            # extraction action, the page has no extractor marker.
            self.assertIsNone(driver.execute_script("return window.__desuarchiveExtractorInstalled;"))

            # Evaluate the production source against Firefox's real DOM.  The
            # scripts do not fetch; the page is the only input.
            driver.execute_script(
                "window.fetch = function () { throw new Error('network access is forbidden'); };"
                "window.XMLHttpRequest = function () { throw new Error('network access is forbidden'); };"
            )
            browser_parser = (
                (EXTENSION_DIR / "src" / "media.js").read_text(encoding="utf-8")
                + "\n"
                + (EXTENSION_DIR / "src" / "parser.js").read_text(encoding="utf-8")
                + "\nreturn DesuArchiveParser.extractThread(document, arguments[0]);"
            )
            result = driver.execute_script(
                browser_parser,
                {
                    "sourceUrl": "https://desuarchive.org/mu/thread/900000001/",
                    "extractedAt": "2026-01-01T00:00:00Z",
                },
            )
            expected = json.loads(EXPECTED_FIXTURE.read_text(encoding="utf-8"))
            comparable = {
                "thread_number": result["thread_number"],
                "subject": result["subject"],
                "source_url": result["source_url"],
                "post_order": result["post_order"],
                "expected_post_count": result["expected_post_count"],
                "complete": result["complete"],
                "youtube": result["youtube"],
                "export_only": result["export_only"],
                "rejected": result["rejected"],
            }
            self.assertEqual(comparable, expected)

            # Marionette can open the temporary extension page once its UUID
            # is obtained from the privileged Firefox context.  This checks
            # the real popup's initial state and explicit-click route gate.
            driver.set_context("chrome")
            popup_url = driver.execute_script(
                "return WebExtensionPolicy.getByID(arguments[0]).getURL('popup.html');",
                addon_id,
            )
            driver.set_context("content")
            driver.get(popup_url)
            status = driver.find_element(By.ID, "status")
            transfer = driver.find_element(By.ID, "transfer")
            self.assertIn("Click Extract", status.text)
            self.assertEqual(transfer.get_attribute("disabled"), "true")

            # The popup does no extraction during load.  Clicking it is the
            # only action here, and the popup page itself is rejected by the
            # exact archive route gate, without any archive request.
            driver.find_element(By.ID, "extract").click()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and "Open one complete" not in status.text:
                time.sleep(0.05)
            self.assertIn("Open one complete", status.text)
            self.assertEqual(transfer.get_attribute("disabled"), "true")

            # Exercise the production companion sender in Firefox against a
            # real authenticated loopback server and temporary SQLite store.
            # The earlier Extract click made no request: the audit log remains
            # empty until this explicit sender call.
            extension_origin = popup_url[:popup_url.index("/popup.html")]
            with tempfile.TemporaryDirectory() as directory:
                store = ManifestStore(Path(directory) / "state.sqlite3")
                probe = socket.socket()
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
                probe.close()
                pairing = Pairing.generate(
                    endpoint=f"http://127.0.0.1:{port}",
                    extension_origin=extension_origin,
                )
                server = CompanionHTTPServer(("127.0.0.1", port), store, pairing)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    manifest = make_manifest(thread_number="900000012")
                    self.assertEqual(store.list_audit_events(), [])
                    transfer_result = driver.execute_async_script(
                        """
                        const done = arguments[arguments.length - 1];
                        DesuArchiveCompanion.sendManifest(arguments[0], arguments[1], {extensionOrigin: arguments[2]})
                          .then((value) => done({ok: true, value}))
                          .catch((error) => done({ok: false, error: String(error)}));
                        """,
                        pairing.to_dict(), manifest, extension_origin,
                    )
                    self.assertTrue(transfer_result["ok"], transfer_result)
                    self.assertEqual(store.get_manifest(manifest["fingerprint"]), manifest)
                    self.assertEqual(
                        [event["event_type"] for event in store.list_audit_events()],
                        ["manifest_accepted"],
                    )
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                    store.close()
        finally:
            driver.quit()


if __name__ == "__main__":
    unittest.main()
