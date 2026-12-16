import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import requests
from core import digest, published
from facebook_publish import FacebookProvider, UPLOAD
from test_direct import Reply, Transport


class Connection:
    def access(self, provider, account):
        assert (provider, account) == ('facebook', '900')
        return 'private-token'


class FacebookPublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'video.mp4'
        self.source.write_bytes(b'video-test')
        self.job = {'id': str(uuid.uuid4()), 'source': str(self.source), 'fingerprint': digest(self.source),
                    'platforms': '["facebook"]', 'caption': 'Um susto durante o combate!', 'extras': '{}'}
        self.clock = patch('facebook_publish.time.time', return_value=1000)
        self.now = self.clock.start()

    def tearDown(self):
        self.clock.stop()
        self.temp.cleanup()

    def provider(self, replies):
        return FacebookProvider(self.root, Connection(), '900', Transport(replies))

    def start(self):
        return Reply(data={'video_id': '111', 'upload_url': UPLOAD + '111'})

    def state(self, phase='complete', **extra):
        return Reply(data={'id': '111', 'status': {'uploading_phase': {'status': phase, **extra}}})

    def test_confirmed_page_reel_required_before_success(self):
        p = self.provider([self.start(), Reply(data={'success': True}), self.state(), Reply(data={'success': True}),
                           Reply(data={'data': [{'id': '999'}]}), self.state(), Reply(data={'data': [{'id': '111'}]})])
        p.submit(self.job)
        self.assertFalse(p.http.calls)
        for _ in range(3):
            self.assertFalse(published(p.status(self.job['id']), ['facebook']))
        self.now.return_value += 31
        self.assertFalse(published(p.status(self.job['id']), ['facebook']))
        self.now.return_value += 31
        self.assertTrue(published(p.status(self.job['id']), ['facebook']))
        self.assertTrue(published(p.status(self.job['id']), ['facebook']))
        self.assertTrue(self.source.exists())
        self.assertNotIn(b'private-token', p.journal(self.job['id']).path.read_bytes())
        self.assertEqual(p.http.calls[3][1]['json']['description'], self.job['caption'])
        self.assertTrue(all(c[1]['allow_redirects'] is False for c in p.http.calls))

    def test_finish_timeout_only_queries_and_never_posts_twice(self):
        p = self.provider([self.start(), Reply(data={'success': True}), self.state(), requests.Timeout()])
        p.submit(self.job); p.status(self.job['id']); p.status(self.job['id'])
        with self.assertRaises(RuntimeError):
            p.status(self.job['id'])
        resumed = self.provider([Reply(data={'data': [{'id': '111'}]})])
        self.assertTrue(published(resumed.status(self.job['id']), ['facebook']))
        self.assertEqual([c[0][0] for c in resumed.http.calls], ['GET'])

    def test_lost_create_and_external_upload_url_never_upload(self):
        for response in [requests.Timeout(), Reply(data={'video_id': '111', 'upload_url': 'https://evil.test'})]:
            self.job['id'] = str(uuid.uuid4())
            p = self.provider([response]); p.submit(self.job)
            try: p.status(self.job['id'])
            except RuntimeError: pass
            self.assertEqual(p.status(self.job['id'])['status'], 'failed')
            self.assertEqual(len(p.http.calls), 1)
            self.assertTrue(self.source.exists())

    def test_interrupted_upload_resumes_exact_same_video_at_provider_offset(self):
        p = self.provider([self.start(), requests.Timeout()]); p.submit(self.job); p.status(self.job['id'])
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        for field in ('bytes_transferred', 'bytes_transfered'):
            with self.subTest(field=field):
                record = p.journal(self.job['id']).read()
                record.update(stage='uploading', upload_attempts=1)
                p.journal(self.job['id']).write(record)
                resumed = self.provider([self.state('in_progress', **{field: 4}), Reply(data={'success': True})])
                resumed.status(self.job['id'])
                args, kw = resumed.http.calls[1]
                self.assertEqual(args[1], UPLOAD + '111')
                self.assertEqual(kw['headers']['offset'], '4')
                self.assertEqual(kw['headers']['Content-Length'], str(self.source.stat().st_size - 4))

    def test_source_change_account_change_and_processing_failure_preserve_original(self):
        p = self.provider([self.start()]); p.submit(self.job); p.status(self.job['id'])
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'alterado'): p.status(self.job['id'])
        p.account_id = '901'
        with self.assertRaisesRegex(RuntimeError, 'original'): p.status(self.job['id'])
        self.assertTrue(self.source.exists())
        p.account_id = '900'
        record = p.journal(self.job['id']).read(); record['stage'] = 'uploaded'; p.journal(self.job['id']).write(record)
        p.http = Transport([Reply(data={'id': '111', 'status': {'processing_phase': {'status': 'error'}}})])
        self.assertFalse(published(p.status(self.job['id']), ['facebook']))

    def test_synthetic_content_not_silently_published_without_disclosure(self):
        p = self.provider([])
        with self.assertRaisesRegex(ValueError, 'sintético'):
            p.submit({**self.job, 'extras': json.dumps({'synthetic': True})})
        self.assertFalse(p.http.calls)


if __name__ == '__main__':
    unittest.main()
