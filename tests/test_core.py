import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from core import Engine, Store, Video, archive, digest, published, scan, validate_folders

class Provider:
    def __init__(self, result=None, fail=False):
        self.calls = 0
        self.fail = fail
        self.result = result or {'status': 'completed', 'results': [{'platform': 'youtube', 'success': True}]}
    def submit(self, job):
        self.calls += 1
        if self.fail:
            raise TimeoutError('network timeout')
        return {'request_id': job['id']}
    def status(self, request_id):
        return self.result

class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.src, self.dst = root / 'in', root / 'out'
        self.src.mkdir()
        self.path = self.src / 'video.mp4'
        self.path.write_bytes(b'test video bytes')
        self.video = Video(self.path, self.path.stat().st_size, 10)
        self.store = Store(root / 'history.db')
        self.stop = threading.Event()
        self.config = dict(source=str(self.src), destination=str(self.dst), profile='test', platforms=['youtube'], caption='{nome}')
    def tearDown(self):
        self.store.close()
        self.temp.cleanup()
    def engine(self, provider):
        return Engine(self.store, provider, self.stop, lambda _: None, poll_seconds=0)
    def test_success_moves_only_after_confirmation(self):
        provider = Provider()
        self.assertTrue(self.engine(provider).process(self.video, self.config))
        self.assertFalse(self.path.exists())
        self.assertEqual(next(self.dst.iterdir()).read_bytes(), b'test video bytes')
        self.assertEqual(self.store.history()[0]['state'], 'archived')
    def test_queue_uses_reviewed_title_and_caption(self):
        from publishing_text import write_text
        write_text(self.path, digest(self.path), 'Tiros no meio da fumaça', 'O confronto continua sem visão.')
        provider = Provider()
        self.engine(provider).process(self.video, self.config)
        job = self.store.history()[0]
        self.assertEqual(json.loads(job['extras'])['youtube_title'], 'Tiros no meio da fumaça')
        self.assertEqual(job['caption'], 'O confronto continua sem visão.')
    def test_custom_queue_caption_keeps_template_with_reviewed_name(self):
        from publishing_text import write_text
        write_text(self.path, digest(self.path), 'Tiros no meio da fumaça', 'Descrição do corte.')
        self.config['caption'] = 'Confira: {nome}'
        self.engine(Provider()).process(self.video, self.config)
        self.assertEqual(self.store.history()[0]['caption'], 'Confira: Tiros no meio da fumaça')
    def test_timeout_resumes_without_resubmission(self):
        provider = Provider(fail=True)
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        self.assertTrue(self.path.exists())
        provider.fail = False
        self.engine(provider).process(self.video, self.config)
        self.assertEqual(provider.calls, 1)

    def test_pending_precedes_random_new_video_and_preserves_request_id(self):
        provider = Provider(fail=True)
        engine = self.engine(provider)
        with self.assertRaises(RuntimeError): engine.process(self.video, self.config)
        ident = self.store.history()[0]['id']
        new = self.src / 'new.mp4'; new.write_bytes(b'new video')
        videos = [Video(new, 9, 1), self.video]
        self.assertEqual(engine.order_pending(videos, self.config), [self.video, videos[0]])
        provider.fail = False
        engine.process(self.video, self.config)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.history()[0]['id'], ident)
        self.assertTrue(new.exists())

    def test_active_media_priority_beats_older_unstarted_pending(self):
        provider = Provider(fail=True)
        engine = self.engine(provider)
        with self.assertRaises(RuntimeError): engine.process(self.video, self.config)
        other = self.src / 'active.mp4'; other.write_bytes(b'active video')
        active = Video(other, 12, 1)
        with self.assertRaises(RuntimeError): engine.process(active, self.config)
        provider.resume_priority = lambda job: 0 if job['source'] == str(other) else 1
        self.assertEqual(engine.order_pending([self.video, active], self.config), [active, self.video])

    def test_missing_or_changed_pending_stops_before_new_upload(self):
        provider = Provider(fail=True)
        engine = self.engine(provider)
        with self.assertRaises(RuntimeError): engine.process(self.video, self.config)
        self.path.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'removido ou alterado'):
            engine.order_pending([self.video], self.config)
        self.path.unlink()
        with self.assertRaisesRegex(RuntimeError, 'removido ou alterado'):
            engine.order_pending([], self.config)
        self.assertEqual(provider.calls, 1)

    def test_pending_other_account_or_folder_does_not_reorder_current_queue(self):
        provider = Provider(fail=True)
        engine = self.engine(provider)
        with self.assertRaises(RuntimeError): engine.process(self.video, self.config)
        other = self.src / 'new.mp4'; other.write_bytes(b'new')
        videos = [Video(other,3,1), self.video]
        self.assertEqual(engine.order_pending(videos, dict(self.config, profile='different')), videos)
        self.assertEqual(engine.order_pending(videos, dict(self.config, source=str(self.dst))), videos)
    def test_partial_failure_keeps_source(self):
        self.config['platforms'].append('tiktok')
        provider = Provider()
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.dst.exists())
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        self.assertEqual(provider.calls, 1)
    def test_draft_and_skipped_are_not_published(self):
        for flag in ['skipped', 'fallback_to_inbox']:
            self.assertFalse(published({'status': 'completed', 'results': {'youtube': {'success': True, flag: True}}}, ['youtube']))
        self.assertFalse(published({'status': 'processing', 'results': {'youtube': {'success': True}}}, ['youtube']))
    def test_duplicate_content_is_skipped(self):
        provider = Provider()
        self.engine(provider).process(self.video, self.config)
        self.path.write_bytes(b'test video bytes')
        self.assertFalse(self.engine(provider).process(self.video, self.config))
        self.assertEqual(provider.calls, 1)
        self.assertTrue(self.path.exists())
    def test_pause_preserves_files(self):
        self.stop.set()
        provider = Provider()
        self.engine(provider).process(self.video, self.config)
        self.assertEqual(provider.calls, 0)
        self.assertTrue(self.path.exists())
    def test_changed_platform_selection_cannot_duplicate(self):
        provider = Provider(fail=True)
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        self.config['platforms'].append('tiktok')
        with self.assertRaisesRegex(RuntimeError, 'seleção original'):
            self.engine(provider).process(self.video, self.config)
        self.assertEqual(provider.calls, 1)
    def test_blocked_request_can_be_reconciled_without_resend(self):
        provider = Provider(result={'status': 'failed', 'results': []})
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        provider.result = {'status': 'completed', 'results': {'youtube': {'success': True}}}
        self.assertTrue(self.engine(provider).process(self.video, self.config))
        self.assertEqual(provider.calls, 1)
    def test_archive_recovery_after_source_removed(self):
        self.engine(Provider()).process(self.video, self.config)
        job = self.store.history()[0]
        job['state'] = 'confirmed'
        self.store.save(job)
        archive(job, self.store)
        self.assertEqual(self.store.history()[0]['state'], 'archived')
    def test_changed_source_is_preserved(self):
        provider = Provider(fail=True)
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        job = self.store.history()[0]
        job['state'] = 'confirmed'
        self.path.write_bytes(b'modified')
        with self.assertRaises(RuntimeError):
            archive(job, self.store)
        self.assertTrue(self.path.exists())
    def test_destination_collision_is_preserved(self):
        provider = Provider(fail=True)
        with self.assertRaises(RuntimeError):
            self.engine(provider).process(self.video, self.config)
        job = self.store.history()[0]
        self.dst.mkdir()
        target = Path(job['destination'])
        target.write_bytes(b'other video')
        with self.assertRaises(RuntimeError):
            archive(job, self.store)
        self.assertEqual(target.read_bytes(), b'other video')
        self.assertTrue(self.path.exists())
    def test_separate_folders(self):
        for dest in [self.src, self.src / 'used', self.src.parent]:
            with self.assertRaises(ValueError):
                validate_folders(self.src, dest)
    def test_sort_all_modes(self):
        self.path.unlink()
        for name, size in [('b.mp4', 2), ('a.mp4', 1), ('c.mp4', 3)]:
            (self.src / name).write_bytes(b'x' * size)
        durations = {'a.mp4': 50, 'b.mp4': 10, 'c.mp4': None}
        probe = lambda p: durations[p.name]
        expected = {'Nome A → Z': 'abc', 'Nome Z → A': 'cba', 'Menor tamanho': 'abc', 'Maior tamanho': 'cba', 'Menor duração': 'bac', 'Maior duração': 'abc'}
        for order, names in expected.items():
            self.assertEqual(''.join(v.path.stem for v in scan(self.src, order, probe)), names)
        self.assertEqual({v.path.stem for v in scan(self.src, 'Aleatório', probe)}, set('abc'))
    def test_unrecognized_video_and_subfolders_excluded(self):
        (self.src / 'notes.txt').write_text('notes')
        (self.src / 'subfolder').mkdir()
        self.assertEqual(len(scan(self.src, 'Nome A → Z', lambda _: None)), 1)

if __name__ == '__main__':
    unittest.main()
