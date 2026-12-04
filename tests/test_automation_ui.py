"""The dashboard serves fake local data and protects its control endpoint."""
import base64
import http.client
import json
import os
import threading
import unittest

from desuarchive_playlists.automation_ui import DashboardServer


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.paused = []
        self.server = DashboardServer(('127.0.0.1', 0), lambda: {'paused': False, 'state': 'Running'}, self.paused.append)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = f'127.0.0.1:{self.server.server_port}'
        self.origin = f'http://{self.host}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def test_bind_rejects_non_loopback(self):
        with self.assertRaises(ValueError):
            DashboardServer(('0.0.0.0', 0), lambda: {}, lambda _: None)

    def test_status_and_security_headers(self):
        status, headers, body = self.request('GET', '/api/status')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['state'], 'Running')
        self.assertEqual(headers['X-Frame-Options'], 'DENY')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertNotIn('Access-Control-Allow-Origin', headers)
        status, _, page = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'textContent', page)
        self.assertNotIn(b'innerHTML', page)

    def test_rejects_cross_origin_and_dns_rebinding(self):
        for headers in ({'Host': 'localhost:' + str(self.server.server_port)},
                        {'Host': 'attacker.example'}, {'Origin': 'http://attacker.example'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request('GET', '/api/status', headers)[0], 403)
        self.assertEqual(self.request('OPTIONS', '/api/pause', {'Origin': 'http://attacker.example'})[0], 501)

    def test_pause_resume_require_exact_origin_and_custom_header(self):
        for headers in ({}, {'Origin': self.origin}, {'X-Dashboard-Request': '1'},
                        {'Origin': 'http://attacker.example', 'X-Dashboard-Request': '1'},
                        {'Origin': self.origin, 'X-Dashboard-Request': 'wrong'},
                        {'Origin': self.origin, 'X-Dashboard-Request': '1', 'Sec-Fetch-Site': 'cross-site'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request('POST', '/api/pause', headers)[0], 403)
        self.assertEqual(self.paused, [])
        headers = {'Origin': self.origin, 'X-Dashboard-Request': '1'}
        self.assertEqual(self.request('POST', '/api/pause', headers)[0], 204)
        self.assertEqual(self.request('POST', '/api/resume', headers)[0], 204)
        self.assertEqual(self.paused, [True, False])

    def test_optional_basic_auth_protects_every_route(self):
        self.server._basic_credentials = b'local:fake-token'
        valid = 'Basic ' + base64.b64encode(b'local:fake-token').decode()
        wrong = 'Basic ' + base64.b64encode(b'other:fake-token').decode()
        for method, path in [('GET', '/'), ('GET', '/api/status'), ('POST', '/api/pause'), ('OPTIONS', '/api/status')]:
            with self.subTest(method=method, path=path):
                status, headers, body = self.request(method, path)
                self.assertEqual(status, 401)
                self.assertIn('Basic', headers['WWW-Authenticate'])
                self.assertNotIn(b'fake-token', body)
                self.assertEqual(self.request(method, path, {'Authorization': wrong})[0], 401)
        self.assertEqual(self.request('GET', '/api/status', {'Authorization': valid})[0], 200)
        self.assertEqual(self.request('POST', '/api/pause', {'Authorization': valid})[0], 403)
        headers = {'Authorization': valid, 'Origin': self.origin, 'X-Dashboard-Request': '1'}
        self.assertEqual(self.request('POST', '/api/pause', headers)[0], 204)
        self.assertEqual(self.paused, [True])

    def test_basic_auth_constructor_validation(self):
        with self.assertRaises(ValueError):
            DashboardServer(('127.0.0.1', 0), lambda: {}, lambda _: None, access_token='')
        server = DashboardServer(('127.0.0.1', 0), lambda: {}, lambda _: None, access_token='fake-token')
        try:
            self.assertEqual(server._basic_credentials, b'local:fake-token')
        finally:
            server.server_close()

    def test_callback_failure_does_not_expose_exception(self):
        def fail():
            raise RuntimeError('private detail')
        self.server.snapshot = fail
        status, _, body = self.request('GET', '/api/status')
        self.assertEqual(status, 500)
        self.assertNotIn(b'private detail', body)


try:
    from selenium import webdriver
    from selenium.webdriver.firefox.options import Options
    from selenium.webdriver.firefox.service import Service
    from selenium.webdriver.support.ui import WebDriverWait
except ImportError:
    webdriver = None


@unittest.skipUnless(webdriver is not None, 'Selenium is not installed')
class DashboardBrowserTests(unittest.TestCase):
    def test_fake_data_rendering_and_pause(self):
        state = {'paused': False, 'state': 'waiting',
                 'message': 'Watching for new work', 'writes_enabled': True, 'confirmed_channel': {'channel_id': 'UCexample', 'title': 'Example channel'}, 'visibility': 'private',
                 'inbox_count': 16, 'waiting_distinct_videos': 20, 'validated_waiting_distinct_videos': 16,
                 'expected_distinct_videos': 1787, 'pending_validation_distinct_videos': 1771,
                 'pending_manifest_count': 16, 'window_capacity': 178,
                 'ready_reason': 'Not enough distinct videos for a full quota window',
                 'quota_used_units': 2400, 'quota_available_units': 6600, 'next_run_at': '2030-01-02T08:00:00Z',
                 'batches': [{'playlist_title': '/bleep/ 0101301215', 'state': 'running'},
                             {'playlist_title': '<img src=x onerror=alert(1)>', 'state': 'sealed'}]}
        def set_paused(value):
            state['paused'] = value
        server = DashboardServer(('127.0.0.1', 0), lambda: state, set_paused)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        options = Options()
        options.add_argument('-headless')
        for name, value in [('toolkit.telemetry.enabled', False), ('datareporting.policy.dataSubmissionEnabled', False),
                            ('app.update.enabled', False), ('network.trr.mode', 5), ('network.proxy.type', 0)]:
            options.set_preference(name, value)
        driver = None
        try:
            driver_path = os.environ.get('GECKODRIVER')
            driver = webdriver.Firefox(options=options, service=Service(executable_path=driver_path))
            driver.set_window_size(1360, 900)
            driver.get(f'http://127.0.0.1:{server.server_port}/')
            expected_text = driver.execute_script('return (1787).toLocaleString()')
            pending_text = driver.execute_script('return (1771).toLocaleString()')
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'waiting').text == expected_text)
            self.assertEqual(driver.find_element('id', 'queue-breakdown').text,
                             '16 of 178 validated videos needed for a new batch')
            self.assertEqual(driver.find_element('id', 'queue-pending').text,
                             f'{pending_text} additional videos awaiting YouTube validation')
            self.assertEqual(driver.find_element('id', 'queue-manifests').text, '16 pending threads')
            self.assertEqual(driver.find_element('id', 'inbox').text, '16')
            self.assertEqual(driver.find_element('id', 'channel').text, 'Example channel')
            self.assertEqual(driver.find_element('id', 'visibility').text, 'private')
            self.assertEqual(driver.find_element('id', 'queue-status').text, '')
            self.assertEqual(driver.find_element('id', 'used').text, '2400')
            self.assertEqual(driver.find_element('id', 'active-playlist').get_attribute('textContent'), '/bleep/ 0101301215')
            self.assertIn('<img src=x onerror=alert(1)>', driver.find_element('id', 'playlists').text)
            self.assertEqual(driver.find_elements('css selector', '#playlists img'), [])
            driver.execute_script('render(arguments[0])', {
                'queue': {'expected_distinct_videos': 0, 'waiting_distinct_videos': 0,
                          'pending_validation_distinct_videos': 0, 'pending_manifest_count': 1,
                          'window_capacity': 0, 'ready_reason': '<img src=x>'}})
            self.assertEqual(driver.find_element('id', 'waiting').text, '0')
            self.assertEqual(driver.find_element('id', 'queue-breakdown').text,
                             '0 validated waiting')
            self.assertEqual(driver.find_element('id', 'queue-pending').text,
                             '0 additional videos awaiting YouTube validation')
            self.assertEqual(driver.find_element('id', 'queue-manifests').text, '1 pending thread')
            self.assertEqual(driver.find_element('id', 'queue-status').text, '<img src=x>')
            self.assertEqual(driver.find_elements('css selector', '#queue-status img'), [])
            driver.execute_script('render(arguments[0])', {'window_capacity': 178, 'waiting_distinct_videos': 2,
                                  'ready_reason': 'not enough distinct usable waiting videos for one clean quota window'})
            self.assertEqual(driver.find_element('id', 'queue-status').text, '')
            driver.execute_script('render(arguments[0])', {'window_capacity': 178, 'ready_reason': 'Wait for quota reset'})
            self.assertEqual(driver.find_element('id', 'queue-status').text, 'Wait for quota reset')
            driver.execute_script('render(arguments[0])', {'waiting_distinct_videos': 9})
            self.assertEqual(driver.find_element('id', 'waiting').text, '—')
            self.assertEqual(driver.find_element('id', 'queue-breakdown').text, '9 validated waiting')
            driver.refresh()
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'waiting').text == expected_text)
            screenshot = os.environ.get('DASHBOARD_SCREENSHOT')
            if screenshot:
                state['batches'][1]['playlist_title'] = '/bleep/ 1231290915'
                driver.refresh()
                WebDriverWait(driver, 10).until(lambda d: '/bleep/ 1231290915' in d.find_element('id', 'playlists').text)
                driver.save_screenshot(screenshot)
                driver.set_window_size(390, 844)
                driver.save_screenshot(screenshot.replace('.png', '-mobile.png'))
                driver.get_full_page_screenshot_as_file(screenshot.replace('.png', '-mobile-full.png'))
            driver.find_element('id', 'toggle').click()
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'state').text == 'Paused')
            self.assertTrue(state['paused'])
            self.assertEqual(driver.find_element('id', 'message').text, 'Paused until resumed')
            self.assertEqual(driver.find_element('id', 'next-detail').text, 'Paused until resumed')
            self.assertEqual(driver.find_element('id', 'next').text, '—')
            if screenshot:
                driver.execute_script('window.scrollTo(0, 0)')
                driver.save_screenshot(screenshot.replace('.png', '-paused-mobile.png'))
                driver.set_window_size(1360, 900)
                driver.save_screenshot(screenshot.replace('.png', '-paused-desktop.png'))
                driver.set_window_size(390, 844)
            driver.find_element('id', 'toggle').click()
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'state').text == 'waiting')
            self.assertFalse(state['paused'])
            state.update(paused=True, writes_enabled=False)
            driver.refresh()
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'toggle').text == 'Intake only')
            self.assertFalse(driver.find_element('id', 'toggle').is_enabled())
            state.update(writes_enabled=True, confirmed_channel=None)
            driver.refresh()
            WebDriverWait(driver, 10).until(lambda d: d.find_element('id', 'toggle').text == 'Resume automation')
            self.assertFalse(driver.find_element('id', 'toggle').is_enabled())
        finally:
            if driver:
                driver.quit()
            server.shutdown()
            server.server_close()
            thread.join()
