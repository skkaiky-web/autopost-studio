import base64
import hashlib
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
import uuid

import requests
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from core import digest, Engine, Store, Video
from multipublish import MultiProvider, queue_profile
from social_oauth import XConnections, X_SCOPES, load_x_client
from vault import Vault
from x_publish import XProvider
from test_direct import Reply, Transport, Connection


class XOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        self.config = {'client_id': 'public-client', 'redirect_uri': f'http://127.0.0.1:{port}/oauth2callback/x'}
        (self.root / 'x-desktop.json').write_text(json.dumps(self.config))
        self.http = Transport([Reply(data={'access_token': 'access', 'refresh_token': 'refresh', 'scope': X_SCOPES, 'expires_in': 0}),
                               Reply(data={'data': {'id': '101', 'username': 'creator'}}),
                               Reply(data={'access_token': 'renewed', 'refresh_token': 'rotated', 'expires_in': 7200})])
        self.conn = XConnections(self.root, self.root, self.http)
        self.workers, self.errors = [], []

    def tearDown(self):
        for thread in self.workers:
            thread.join(5)
        self.temp.cleanup()
        if self.errors:
            raise self.errors[0]

    def browser(self, url, denied=False):
        self.assertEqual(urlsplit(url).netloc, 'x.com')
        self.params = parse_qs(urlsplit(url).query)
        redirect = self.params['redirect_uri'][0]
        def callback():
            try:
                bad = requests.get(redirect, params={'state': 'wrong', 'code': 'bad'}, timeout=3)
                self.assertEqual(bad.status_code, 400)
                result = requests.get(redirect, params={'state': self.params['state'][0],
                    **({'error': 'access_denied'} if denied else {'code': 'private-code'})}, timeout=3)
                self.assertEqual(result.status_code, 200)
                self.assertNotIn('private-code', result.text)
            except Exception as exc:
                self.errors.append(exc)
        worker = threading.Thread(target=callback)
        self.workers.append(worker)
        worker.start()
        return True

    def test_pkce_scopes_refresh_rotation_and_encrypted_storage(self):
        account = self.conn.connect('twitter', threading.Event(), self.browser, timeout=5)
        self.assertEqual(account, {'id': '101', 'name': '@creator'})
        exchange = self.http.calls[0][1]['data']
        expected = base64.urlsafe_b64encode(hashlib.sha256(exchange['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(self.params['code_challenge'], [expected])
        self.assertNotIn('client_secret', exchange)
        self.assertEqual(exchange['redirect_uri'], self.config['redirect_uri'])
        self.assertNotIn(b'refresh', self.conn.vault.path.read_bytes())
        self.assertEqual(self.conn.access('twitter', '101'), 'renewed')
        self.assertEqual(self.conn.vault.read()['tokens']['refresh_token'], 'rotated')
        self.conn.disconnect('twitter')
        self.assertEqual(self.conn.accounts(), {})

    def test_denial_does_not_exchange_or_save(self):
        with self.assertRaisesRegex(RuntimeError, 'cancelou'):
            self.conn.connect('twitter', threading.Event(), lambda u: self.browser(u, True), timeout=5)
        self.assertFalse(self.http.calls)
        self.assertFalse(self.conn.vault.path.exists())

    def test_missing_scope_does_not_save(self):
        self.http.replies[0].data['scope'] = 'users.read'
        with self.assertRaisesRegex(RuntimeError, 'permissões'):
            self.conn.connect('twitter', threading.Event(), self.browser, timeout=5)
        self.assertFalse(self.conn.vault.path.exists())

    def test_config_rejects_secrets_and_non_loopback_callbacks(self):
        for config in [dict(self.config, client_secret='never-package'),
                       dict(self.config, redirect_uri='https://other.example/callback'),
                       dict(self.config, redirect_uri='http://127.0.0.1:45000/oauth2callback/x?code=x')]:
            (self.root / 'x-desktop.json').write_text(json.dumps(config))
            with self.assertRaises(RuntimeError):
                load_x_client(self.root)


class XUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'video.mp4'
        self.source.write_bytes(b'video')
        self.job = {'id': str(uuid.uuid4()), 'platforms': '["twitter"]', 'source': str(self.source),
                    'fingerprint': digest(self.source), 'caption': 'A cena do vídeo', 'extras': '{}'}

    def tearDown(self):
        self.temp.cleanup()

    def provider(self, replies):
        return XProvider(self.root, Connection(), '101', Transport(replies))

    def replies(self):
        return [Reply(data={'data': {'id': '200', 'media_key': '13_200'}}), Reply(204),
                Reply(data={'data': {'id': '200'}}), Reply(201, {'data': {'id': '300'}}),
                Reply(data={'data': {'id': '300', 'author_id': '101', 'attachments': {'media_keys': ['13_200']}}})]

    def test_complete_requires_post_with_video_and_expected_author(self):
        p = self.provider(self.replies())
        p.submit(self.job)
        result = p.status(self.job['id'])
        self.assertTrue(result['results'][0]['success'])
        self.assertEqual(p.http.calls[1][1]['data'], {'segment_index': '0'})
        self.assertEqual(p.http.calls[3][1]['json'], {'text': self.job['caption'], 'media': {'media_ids': ['200']}})
        self.assertEqual(p.status(self.job['id']), result)
        self.assertEqual(len(p.http.calls), 5)

    def test_lost_publish_response_is_not_repeated(self):
        replies = self.replies()[:3] + [requests.Timeout()]
        p = self.provider(replies)
        p.submit(self.job)
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        resumed = self.provider([])
        self.assertEqual(resumed.status(self.job['id'])['status'], 'failed')
        self.assertFalse(resumed.http.calls)
        self.assertTrue(self.source.exists())

    def test_retry_segment_keeps_same_media_id_and_index(self):
        p = self.provider(self.replies()[:1] + [requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        resumed = self.provider(self.replies()[1:])
        self.assertTrue(resumed.status(self.job['id'])['results'][0]['success'])
        self.assertTrue(resumed.http.calls[0][0][1].endswith('/200/append'))
        self.assertEqual(resumed.http.calls[0][1]['data']['segment_index'], '0')

    def test_lost_finalize_response_queries_status(self):
        p = self.provider(self.replies()[:2] + [requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        resumed = self.provider([Reply(data={'data': {'processing_info': {'state': 'succeeded'}}})] + self.replies()[3:])
        self.assertTrue(resumed.status(self.job['id'])['results'][0]['success'])
        self.assertEqual(resumed.http.calls[0][0], ('GET', 'https://api.x.com/2/media/upload'))

    def test_different_author_preserves_original(self):
        replies = self.replies()
        replies[-1].data['data']['author_id'] = '999'
        p = self.provider(replies)
        p.submit(self.job)
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
        self.assertTrue(self.source.exists())


class FakeProvider:
    def __init__(self, root, platform):
        self.root, self.platform = root, platform
        self.account_id = platform + '-account'
        self.submits, self.uploads = 0, 0
        self.ready = True

    def journal(self, ident):
        return Vault(self.root / self.platform / (ident + '.bin'))

    def submit(self, job):
        self.submits += 1
        self.journal(job['id']).write({'started': True})

    def status(self, ident):
        vault = self.journal(ident)
        record = vault.read()
        if not record:
            return {'status': 'failed', 'results': [{'platform': self.platform, 'success': False}]}
        if not record.get('sent'):
            self.uploads += 1
            record['sent'] = True
            vault.write(record)
        return {'status': 'completed' if self.ready else 'processing',
                'results': [{'platform': self.platform, 'success': self.ready, 'video_id': 'video'}]}


class MultiTests(unittest.TestCase):
    def test_active_instagram_with_other_selection_or_folder_requires_original_queue(self):
        ig = FakeProvider(self.root, 'instagram')
        providers = dict(self.providers, instagram=ig)
        p = MultiProvider(self.root, providers, self.store)
        job = dict(self.job, platforms=json.dumps(sorted(providers)))
        self.store.save(job)
        p.submit(job)
        child = p.journal(job['id']).read()['entries']['instagram']['job']['id']
        ig.journal(child).write({'stage':'processing'})
        config = {'source':str(self.source_dir),'profile':job['profile'],'platforms':list(providers)}
        p.validate_pending(config)
        for change in [dict(platforms=['instagram']),dict(source=str(self.root/'other')),dict(profile='other')]:
            with self.assertRaisesRegex(RuntimeError,'destinos: Instagram, X / Twitter, YouTube'):
                p.validate_pending(dict(config,**change))
        self.assertEqual(ig.uploads,0)
        ig.account_id='different-account'
        p.validate_pending(dict(config,platforms=['instagram']))

    def test_resume_priority_uses_active_instagram_journal_without_network_or_mutation(self):
        ig = FakeProvider(self.root, 'instagram')
        p = MultiProvider(self.root, {'instagram': ig}, self.store)
        job = dict(self.job, platforms='["instagram"]')
        p.submit(job)
        parent_before = p.journal(job['id']).path.read_bytes()
        child = p.journal(job['id']).read()['entries']['instagram']['job']['id']
        for stage, expected in [('prepared',1),('processing',0),('posting',0),('verifying',0),('complete',1),('failed',1)]:
            ig.journal(child).write({'stage':stage})
            self.assertEqual(p.resume_priority(job),expected)
        self.assertEqual(p.journal(job['id']).path.read_bytes(), parent_before)
        self.assertEqual(ig.uploads,0)
        self.assertEqual(ig.submits,0)
        ig.account_id = 'different'
        ig.journal(child).write({'stage':'processing'})
        self.assertEqual(p.resume_priority(job),1)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source_dir = self.root / 'input'
        self.source_dir.mkdir()
        self.source = self.source_dir / 'video.mp4'
        self.source.write_bytes(b'video')
        self.store = Store(self.root / 'history.db')
        self.providers = {p: FakeProvider(self.root, p) for p in ('youtube', 'twitter')}
        self.job = {'id': str(uuid.uuid4()), 'fingerprint': digest(self.source), 'source': str(self.source),
                    'destination': str(self.root / 'out' / 'video.mp4'), 'profile': 'multi', 'platforms': '["twitter", "youtube"]',
                    'caption': 'Título', 'extras': '{"publishing_protocol":"multi-v1"}', 'state': 'submitted', 'response': '{}', 'updated': 0}

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_changed_selection_reuses_successful_platform(self):
        first = MultiProvider(self.root, self.providers, self.store)
        first.submit(self.job)
        self.assertEqual(first.status(self.job['id'])['status'], 'completed')
        other = dict(self.job, id=str(uuid.uuid4()), platforms='["youtube"]')
        one = MultiProvider(self.root, {'youtube': self.providers['youtube']}, self.store)
        one.submit(other)
        self.assertEqual(one.status(other['id'])['status'], 'completed')
        self.assertEqual(self.providers['youtube'].submits, 1)
        self.assertEqual(self.providers['youtube'].uploads, 1)

    def test_account_change_cannot_resume_old_request(self):
        p = MultiProvider(self.root, self.providers, self.store)
        p.submit(self.job)
        self.providers['twitter'].account_id = 'other'
        with self.assertRaisesRegex(RuntimeError, 'originais'):
            p.status(self.job['id'])
        self.assertFalse(any(x.uploads for x in self.providers.values()))

    def test_adopts_legacy_youtube_and_never_reuploads_unknown(self):
        yt = self.providers['youtube']
        old = dict(self.job, id=str(uuid.uuid4()), platforms='["youtube"]', profile='direct:youtube:' + yt.account_id, extras='{}')
        self.store.save(old)
        p = MultiProvider(self.root, self.providers, self.store)
        p.submit(self.job)
        result = p.status(self.job['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(yt.submits, 0)
        self.assertEqual(yt.uploads, 0)
        self.assertTrue(self.source.exists())

    def test_recovers_parent_local_preparation_after_crash(self):
        self.store.save(self.job)
        p = MultiProvider(self.root, self.providers, self.store)
        self.assertEqual(p.status(self.job['id'])['status'], 'completed')
        self.assertEqual(sum(x.uploads for x in self.providers.values()), 2)

    def test_engine_waits_for_every_destination_before_archive(self):
        self.providers['twitter'].ready = False
        stop = threading.Event()
        def report(message):
            if 'Aguardando confirmação' in message:
                stop.set()
        p = MultiProvider(self.root, self.providers, self.store)
        engine = Engine(self.store, p, stop, report, poll_seconds=0)
        config = {'source': str(self.source_dir), 'destination': str(self.root / 'out'), 'profile': 'multi',
                  'platforms': ['twitter', 'youtube'], 'caption': '{nome}', 'extras': {'publishing_protocol': 'multi-v1'}}
        self.assertFalse(engine.process(Video(self.source, 5, 10), config))
        self.assertTrue(self.source.exists())
        stop.clear()
        self.providers['twitter'].ready = True
        self.assertTrue(engine.process(Video(self.source, 5, 10), config))
        self.assertFalse(self.source.exists())
        self.assertEqual(self.providers['youtube'].uploads, 1)
        self.assertEqual(self.providers['twitter'].uploads, 1)


if __name__ == '__main__':
    unittest.main()
