import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
import requests
from connections import server_url
from core import digest, Engine, Store, Video
from direct import DirectProvider
from vault import Vault, protect


class Reply:
    def __init__(self, code=200, data=None, headers=None):
        self.status_code, self.data, self.headers = code, data or {}, headers or {}
    def json(self):
        return self.data


class Transport:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
    def request(self, *args, **kw):
        self.calls.append((args, kw))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class Connection:
    def access(self, *args):
        return 'access-secret'


class DirectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'original.mp4'
        self.source.write_bytes(b'12345678')
        self.job = {'id': str(uuid.uuid4()), 'source': str(self.source), 'fingerprint': digest(self.source),
                    'platforms': '["youtube"]', 'caption': 'Example', 'extras': json.dumps({'privacy': 'public', 'made_for_kids': False})}
    def tearDown(self):
        self.temp.cleanup()
    def provider(self, replies):
        return DirectProvider(self.root, Connection(), 'channel', Transport(replies))
    def test_dpapi_storage(self):
        vault = Vault(self.root / 'secret.bin')
        vault.write({'token': 'sensitive-token'})
        self.assertNotIn(b'sensitive-token', vault.path.read_bytes())
        self.assertEqual(vault.read()['token'], 'sensitive-token')
    def test_resume_after_lost_final_chunk_response(self):
        p = self.provider([Reply(headers={'Location': 'https://www.googleapis.com/upload/session'}), Reply(308), requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        self.assertEqual(p.journal(self.job['id']).read()['stage'], 'uploading')
        next_p = self.provider([Reply(data={'id': 'vid'}), Reply(data={'items': [{'status': {'uploadStatus': 'processed', 'privacyStatus': 'public'}}]})])
        result = next_p.status(self.job['id'])
        self.assertTrue(result['results'][0]['success'])
        self.assertTrue(all(call[0][0] != 'POST' for call in next_p.http.calls))
        self.assertEqual(next_p.http.calls[0][1]['headers']['Content-Range'], 'bytes */8')
    def test_initialization_timeout_never_retries(self):
        p = self.provider([requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
        self.assertEqual(len(p.http.calls), 1)
    def test_upload_uses_exact_reviewed_title_without_filename_suffix(self):
        options = json.loads(self.job['extras'])
        options['youtube_title'] = 'A fumaça fechou tudo… e os tiros continuaram'
        self.job['extras'] = json.dumps(options)
        p = self.provider([requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        self.assertEqual(p.http.calls[0][1]['json']['snippet']['title'], options['youtube_title'])
    def test_resume_uses_acknowledged_offset(self):
        p = self.provider([Reply(headers={'Location': 'https://www.googleapis.com/upload/session'}),
                           Reply(308, headers={'Range': 'bytes=0-3'}), Reply(308)])
        p.submit(self.job)
        self.assertEqual(p.status(self.job['id'])['status'], 'processing')
        self.assertEqual(p.http.calls[-1][1]['data'], b'5678')
        self.assertEqual(p.http.calls[-1][1]['headers']['Content-Range'], 'bytes 4-7/8')
    def test_private_restriction_is_not_public_success(self):
        p = self.provider([Reply(headers={'Location': 'https://www.googleapis.com/upload/session'}), Reply(data={'id': 'vid'}),
                           Reply(data={'items': [{'status': {'uploadStatus': 'processed', 'privacyStatus': 'private'}}]})])
        p.submit(self.job)
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
        self.assertTrue(self.source.exists())
    def test_external_upload_url_rejected(self):
        p = self.provider([Reply(headers={'Location': 'https://evil.test/upload'})])
        p.submit(self.job)
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
        self.assertEqual(len(p.http.calls), 1)
    def test_changed_original_stops_before_network(self):
        p = self.provider([])
        p.submit(self.job)
        self.source.write_bytes(b'changed')
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        self.assertFalse(p.http.calls)
    def test_missing_journal_never_creates_upload(self):
        p = self.provider([])
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
    def test_server_origin_validation(self):
        for value in ['http://example.com', 'https://user:pass@example.com', 'https://example.com/path', 'https://example.com?secret=1']:
            with self.assertRaises(ValueError):
                server_url(value)
    def test_engine_archives_only_confirmed_direct_video(self):
        source_dir = self.root / 'input'
        source_dir.mkdir()
        moved = source_dir / self.source.name
        self.source.rename(moved)
        config = {'source': str(source_dir), 'destination': str(self.root / 'output'), 'profile': 'direct:youtube:channel',
                  'platforms': ['youtube'], 'caption': '{nome}', 'extras': {'privacy': 'public', 'made_for_kids': False}}
        provider = self.provider([Reply(headers={'Location': 'https://www.googleapis.com/upload/session'}), Reply(308),
                                  Reply(data={'id': 'video'}), Reply(data={'items': [{'status': {'uploadStatus': 'processed', 'privacyStatus': 'public'}}]})])
        store = Store(self.root / 'history.db')
        try:
            engine = Engine(store, provider, threading.Event(), lambda _: None, poll_seconds=0)
            self.assertTrue(engine.process(Video(moved, 8, 10), config))
            self.assertFalse(moved.exists())
            self.assertEqual(next((self.root / 'output').iterdir()).read_bytes(), b'12345678')
            self.assertEqual(store.history()[0]['state'], 'archived')
        finally:
            store.close()


class BrokerTests(unittest.TestCase):
    def setUp(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from oauth_service import create_app, SCOPES
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'oauth.db'
        self.transport = Transport([Reply(data={'access_token': 'secret-access', 'refresh_token': 'secret-refresh', 'expires_in': 0, 'scope': SCOPES}),
                                    Reply(data={'items': [{'id': 'channel', 'snippet': {'title': 'My Channel'}}]}),
                                    Reply(data={'access_token': 'new-access', 'expires_in': 3600})])
        env = {'AUTOPOST_PUBLIC_URL': 'https://connect.example.com', 'AUTOPOST_ENCRYPTION_KEY': Fernet.generate_key().decode(),
               'AUTOPOST_DATABASE': str(self.db), 'GOOGLE_CLIENT_ID': 'client', 'GOOGLE_CLIENT_SECRET': 'secret'}
        self.client = TestClient(create_app(env, self.transport))
    def tearDown(self):
        self.client.close()
        self.temp.cleanup()
    def start(self):
        response = self.client.post('/oauth/start/youtube')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.state = parse_qs(urlsplit(data['authorize_url']).query)['state'][0]
        self.headers = {'Authorization': 'Bearer ' + data['poll_secret']}
        self.poll = '/oauth/poll/' + data['session_id']
    def test_state_poll_refresh_disconnect(self):
        self.start()
        self.assertEqual(self.client.get(self.poll).status_code, 401)
        self.assertEqual(self.client.get('/oauth/callback/youtube?state=invalid&code=code').status_code, 400)
        self.assertFalse(self.transport.calls)
        callback = '/oauth/callback/youtube?state=' + self.state + '&code=code'
        self.assertEqual(self.client.get(callback).status_code, 200)
        self.assertEqual(self.client.get(callback).status_code, 400)
        result = self.client.get(self.poll, headers=self.headers)
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        account = result.json()['account']
        self.assertEqual(account['id'], 'channel')
        self.assertNotIn('access_token', result.text)
        self.assertEqual(self.client.get(self.poll, headers=self.headers).json(), result.json())
        self.assertNotIn(b'secret-refresh', self.db.read_bytes())
        grant = '/grants/' + account['grant_id']
        auth = {'Authorization': 'Bearer ' + account['grant_secret']}
        self.assertEqual(self.client.post(grant + '/access').status_code, 401)
        access = self.client.post(grant + '/access', headers=auth)
        self.assertEqual(access.json()['access_token'], 'new-access')
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(self.client.delete(grant, headers=auth).status_code, 200)
        self.assertEqual(self.client.post(grant + '/access', headers=auth).status_code, 401)
    def test_denial_never_exchanges_code(self):
        self.start()
        self.client.get('/oauth/callback/youtube', params={'state': self.state, 'error': 'access_denied'})
        self.assertEqual(self.client.get(self.poll, headers=self.headers).json()['status'], 'failed')
        self.assertFalse(self.transport.calls)
    def test_unimplemented_network_is_explicitly_disabled(self):
        self.assertFalse(self.client.get('/capabilities').json()['tiktok']['publish'])
        self.assertEqual(self.client.post('/oauth/start/tiktok').status_code, 409)


if __name__ == '__main__':
    unittest.main()
