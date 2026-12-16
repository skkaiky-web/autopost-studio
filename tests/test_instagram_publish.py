import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import requests
from core import digest, published
from hosted_oauth import InstagramConnections
from instagram_publish import InstagramProvider, InstagramAuthorizationError
from test_direct import Reply, Transport


class Staging:
    def __init__(self):
        self.uploads, self.releases = [], []
    def access(self, provider, account):
        assert (provider, account) == ('instagram', '900')
        return 'token-private'
    def stage_media(self, account, job_id, source, fingerprint):
        self.uploads.append(job_id)
        return {'status': 'ready', 'video_url': 'https://auth.example.test/media/' + 's' * 43}
    def release_media(self, account, job_id):
        self.releases.append(job_id)


class InstagramPublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'original.mp4'
        self.source.write_bytes(b'local-test-video')
        self.job = {'id': str(uuid.uuid4()), 'source': str(self.source), 'fingerprint': digest(self.source),
                    'platforms': '["instagram"]', 'caption': 'Um susto no meio do combate!', 'extras': '{"synthetic":true}'}
        self.conn = Staging()
        self.clock = patch('instagram_publish.time.time', return_value=1000)
        self.now = self.clock.start()
    def tearDown(self):
        self.clock.stop()
        self.temp.cleanup()
    def provider(self, replies, preflight=True):
        return InstagramProvider(self.root, self.conn, '900', Transport(([Reply(data={'user_id': '900'})] if preflight else []) + replies))
    def state(self, value):
        return Reply(data={'id': '111', 'status_code': value})
    def test_reel_requires_published_status_not_just_upload_or_publish_receipt(self):
        p = self.provider([Reply(data={'id': '111'}), self.state('FINISHED'), Reply(data={'id': '222'}), self.state('PUBLISHED')])
        p.submit(self.job)
        self.assertEqual(p.http.calls, [])
        self.assertFalse(published(p.status(self.job['id']), ['instagram']))
        body = p.http.calls[1][1]['json']
        self.assertEqual(body['caption'], self.job['caption'])
        self.assertEqual(body['media_type'], 'REELS')
        self.assertTrue(body['is_ai_generated'])
        self.assertFalse(published(p.status(self.job['id']), ['instagram']))
        self.now.return_value += 61
        self.assertTrue(published(p.status(self.job['id']), ['instagram']))
        self.assertEqual(p.status(self.job['id'])['results'][0]['video_id'], '222')
        self.assertEqual(len(p.http.calls), 5)
        self.assertTrue(self.source.exists())
        self.assertEqual(len(self.conn.releases), 1)
        self.assertNotIn(b'token-private', p.journal(self.job['id']).path.read_bytes())
    def test_lost_publish_response_recovers_by_container_without_second_post(self):
        p = self.provider([Reply(data={'id': '111'}), self.state('FINISHED'), requests.Timeout()])
        p.submit(self.job)
        p.status(self.job['id'])
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        recovered = self.provider([self.state('PUBLISHED')], preflight=False)
        self.assertTrue(published(recovered.status(self.job['id']), ['instagram']))
        self.assertEqual([c[0][0] for c in recovered.http.calls], ['GET'])
        self.assertEqual(len(self.conn.uploads), 1)
    def test_lost_create_response_never_creates_another_container(self):
        p = self.provider([requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        p = self.provider([])
        self.assertEqual(p.status(self.job['id'])['status'], 'failed')
        self.assertTrue(self.source.exists())
    def test_processing_outage_preserves_original_and_polls_at_most_once_a_minute(self):
        p = self.provider([Reply(data={'id': '111'})] + [self.state('IN_PROGRESS')] * 5)
        p.submit(self.job)
        p.status(self.job['id'])
        for _ in range(5):
            result = p.status(self.job['id'])
            p.status(self.job['id'])
            self.now.return_value += 60
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(len(p.http.calls), 7)
        self.assertTrue(self.source.exists())
    def test_changed_video_and_wrong_account_are_blocked_before_upload(self):
        p = self.provider([])
        p.submit(self.job)
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'alterado'): p.status(self.job['id'])
        p.account_id = '901'
        with self.assertRaisesRegex(RuntimeError, 'original'): p.status(self.job['id'])
        self.assertEqual(self.conn.uploads, [])
    def test_wrong_container_or_failed_processing_never_marks_success(self):
        for response in [Reply(data={'id': '999', 'status_code': 'PUBLISHED'}), self.state('ERROR')]:
            self.job['id'] = str(uuid.uuid4())
            p = self.provider([Reply(data={'id': '111'}), response])
            p.submit(self.job)
            p.status(self.job['id'])
            self.assertFalse(published(p.status(self.job['id']), ['instagram']))
    def test_no_second_publish_after_ambiguous_timeout_and_finished_status(self):
        p = self.provider([Reply(data={'id': '111'}), self.state('FINISHED'), requests.Timeout()] + [self.state('FINISHED')] * 5)
        p.submit(self.job)
        p.status(self.job['id'])
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        for _ in range(5):
            result = p.status(self.job['id'])
            self.now.return_value += 60
        self.assertEqual(result['status'], 'failed')
        posts = [c for c in p.http.calls if c[0][0] == 'POST' and c[0][1].endswith('media_publish')]
        self.assertEqual(len(posts), 1)

    def auth_error(self):
        return Reply(401, {'error': {'code': 190, 'type': 'OAuthException', 'message': 'private provider message'}})

    def test_revoked_token_stops_before_staging_and_can_resume_after_reconnect(self):
        p = self.provider([self.auth_error()], preflight=False)
        p.submit(self.job)
        with self.assertRaisesRegex(InstagramAuthorizationError, 'Conectar conta'):
            p.status(self.job['id'])
        self.assertEqual(self.conn.uploads, [])
        self.assertEqual(p.journal(self.job['id']).read()['stage'], 'prepared')
        resumed = self.provider([Reply(data={'id':'111'})])
        self.assertEqual(resumed.status(self.job['id'])['status'], 'processing')

    def test_explicit_auth_rejection_at_create_is_retryable_but_generic_401_is_not(self):
        for reply, stage in [(self.auth_error(), 'prepared'), (Reply(401, {}), 'creating')]:
            self.job['id'] = str(uuid.uuid4())
            p = self.provider([reply])
            p.submit(self.job)
            with self.assertRaises(RuntimeError): p.status(self.job['id'])
            self.assertEqual(p.journal(self.job['id']).read()['stage'], stage)

    def test_explicit_auth_rejection_at_publish_preserves_container(self):
        p = self.provider([Reply(data={'id':'111'}), self.state('FINISHED'), self.auth_error()])
        p.submit(self.job)
        p.status(self.job['id'])
        with self.assertRaises(InstagramAuthorizationError): p.status(self.job['id'])
        record = p.journal(self.job['id']).read()
        self.assertEqual((record['stage'], record['container_id']), ('processing','111'))
        resumed = self.provider([self.state('FINISHED'), Reply(data={'id':'222'})], preflight=False)
        resumed.status(self.job['id'])
        self.assertEqual(resumed.journal(self.job['id']).read()['stage'], 'verifying')

    def test_preflight_wrong_account_never_uploads(self):
        p = self.provider([Reply(data={'user_id':'901'})], preflight=False)
        p.submit(self.job)
        with self.assertRaisesRegex(RuntimeError, 'conta original'): p.status(self.job['id'])
        self.assertEqual(self.conn.uploads, [])


class InstagramStagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'social-desktop.json').write_text(json.dumps({'auth_server': 'https://auth.example.test', 'instagram_client_id': '123'}))
        self.source = self.root / 'test.mp4'
        self.source.write_bytes(b'1234')
        self.job_id = str(uuid.uuid4())
        self.media = {'status': 'ready', 'size': 4, 'sha256': digest(self.source),
                      'video_url': 'https://auth.example.test/media/' + 's' * 43, 'expires_at': time.time() + 7200}
    def tearDown(self): self.temp.cleanup()
    def connector(self, replies):
        conn = InstagramConnections(self.root, self.root, Transport(replies))
        conn.save('instagram', {'id': '900', 'name': 'test', 'grant_id': 'g' * 43, 'grant_secret': 'p' * 43})
        return conn
    def test_completed_staging_is_reused_without_upload(self):
        conn = self.connector([Reply(data={'instagram': {'publish': True}}), Reply(data=self.media)])
        self.assertEqual(conn.stage_media('900', self.job_id, self.source, digest(self.source)), self.media)
        self.assertFalse(any(c[0][0] == 'PUT' for c in conn.http.calls))
    def test_pending_staging_streams_exact_file_without_redirects(self):
        conn = self.connector([Reply(data={'instagram': {'publish': True}}), Reply(data={**self.media, 'status': 'pending'}), Reply(data=self.media)])
        conn.stage_media('900', self.job_id, self.source, digest(self.source))
        args, kw = conn.http.calls[-1]
        self.assertEqual(args[0], 'PUT')
        self.assertFalse(kw['allow_redirects'])
        self.assertEqual(kw['headers']['Content-Length'], '4')
        self.assertTrue(kw['data'].closed)
    def test_wrong_hash_external_url_and_expiry_are_rejected(self):
        for change in [{'sha256': '0' * 64}, {'video_url': 'https://evil.test/video.mp4'}, {'expires_at': 0}]:
            conn = self.connector([Reply(data={'instagram': {'publish': True}}), Reply(data={**self.media, **change})])
            with self.assertRaisesRegex(RuntimeError, 'temporário válido'):
                conn.stage_media('900', self.job_id, self.source, digest(self.source))
    def test_missing_server_staging_stops_before_upload(self):
        conn = self.connector([Reply(data={'instagram': {'publish': False}})])
        with self.assertRaisesRegex(RuntimeError, 'armazenamento'):
            conn.stage_media('900', self.job_id, self.source, digest(self.source))
        self.assertEqual(len(conn.http.calls), 1)
