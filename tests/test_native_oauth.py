import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from native_oauth import NativeConnections, SCOPES
from test_direct import Reply, Transport


class NativeOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'google-desktop.json').write_text(json.dumps({'installed': {'client_id': 'test.apps.googleusercontent.com', 'client_secret': 'desktop-value'}}))
        self.http = Transport([Reply(data={'access_token': 'access-secret', 'refresh_token': 'refresh-secret', 'scope': SCOPES, 'expires_in': 0}),
                               Reply(data={'items': [{'id': 'my-channel', 'snippet': {'title': 'Meu canal'}}]}),
                               Reply(data={'access_token': 'refreshed', 'expires_in': 3600})])
        self.connection = NativeConnections(self.root, self.root, self.http)
        self.workers = []
        self.errors = []
    def tearDown(self):
        for worker in self.workers:
            worker.join(5)
        self.temp.cleanup()
        if self.errors:
            raise self.errors[0]
    def browser(self, url, deny=False, tamper=False):
        self.params = parse_qs(urlsplit(url).query)
        self.assertEqual(urlsplit(url).hostname, 'accounts.google.com')
        redirect = self.params['redirect_uri'][0]
        self.assertEqual(urlsplit(redirect).hostname, '127.0.0.1')
        def callback():
            try:
                if tamper:
                    bad = requests.get(redirect, params={'state': 'wrong', 'code': 'evil'}, timeout=3)
                    self.assertEqual(bad.status_code, 400)
                values = {'state': self.params['state'][0]}
                values.update({'error': 'access_denied'} if deny else {'code': 'private-code'})
                response = requests.get(redirect, params=values, timeout=3)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn('private-code', response.text)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            except Exception as exc:
                self.errors.append(exc)
        worker = threading.Thread(target=callback)
        self.workers.append(worker)
        worker.start()
        return True
    def test_browser_callback_pkce_persistence_refresh_disconnect(self):
        result = self.connection.connect('youtube', threading.Event(), lambda url: self.browser(url, tamper=True), timeout=5)
        self.assertEqual(result, {'id': 'my-channel', 'name': 'Meu canal'})
        exchange = self.http.calls[0][1]['data']
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(self.params['code_challenge'], [challenge])
        self.assertEqual(exchange['redirect_uri'], self.params['redirect_uri'][0])
        self.assertNotIn(b'refresh-secret', self.connection.vault.path.read_bytes())
        restarted = NativeConnections(self.root, self.root, self.http)
        self.assertEqual(restarted.accounts()['youtube']['id'], 'my-channel')
        self.assertEqual(restarted.access('youtube', 'my-channel'), 'refreshed')
        restarted.disconnect('youtube')
        self.assertEqual(restarted.accounts(), {})
    def test_denied_login_never_exchanges_or_saves(self):
        with self.assertRaisesRegex(RuntimeError, 'cancelou'):
            self.connection.connect('youtube', threading.Event(), lambda url: self.browser(url, deny=True), timeout=5)
        self.assertFalse(self.http.calls)
        self.assertFalse(self.connection.vault.path.exists())
    def test_cancel_closes_listener_without_network_exchange(self):
        stop = threading.Event()
        def cancel(url):
            self.params = parse_qs(urlsplit(url).query)
            stop.set()
            return True
        with self.assertRaisesRegex(RuntimeError, 'cancelada'):
            self.connection.connect('youtube', stop, cancel)
        with self.assertRaises(requests.ConnectionError):
            requests.get(self.params['redirect_uri'][0], timeout=1)
        self.assertFalse(self.http.calls)
    def test_missing_registration_does_not_open_fake_login(self):
        (self.root / 'google-desktop.json').unlink()
        connection = NativeConnections(self.root, self.root, self.http)
        with self.assertRaisesRegex(RuntimeError, 'ativado'):
            connection.connect('youtube', threading.Event(), lambda _: self.fail('Must not open login without app registration'))
    def test_incomplete_permissions_never_saves_account(self):
        self.http.replies[0] = Reply(data={'access_token': 'access-secret', 'refresh_token': 'refresh-secret', 'scope': 'openid'})
        with self.assertRaisesRegex(RuntimeError, 'permissões'):
            self.connection.connect('youtube', threading.Event(), self.browser, timeout=5)
        self.assertFalse(self.connection.vault.path.exists())
        self.assertEqual(len(self.http.calls), 1)


if __name__ == '__main__':
    unittest.main()
